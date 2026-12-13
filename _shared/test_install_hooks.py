#!/usr/bin/env python3
"""
test_install_hooks.py - unit tests for install_hooks.py

Covered behavior:
  - install: add hooks to empty settings
  - idempotency: skip when the same hook already exists
  - uninstall: remove exactly marker-managed hooks
  - empty uninstall: return not_found when no hooks exist
  - status: return installed / missing accurately
  - preserve existing settings keys
  - preserve other hooks without managed markers
  - skip uninstalled frameworks when directories are absent
  - recover corrupt JSON by backing up and starting from empty settings
  - dry-run: leave files unchanged

Usage:

  python test_install_hooks.py              # Run unittest directly
"""

import base64
import builtins
import concurrent.futures
import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import atomic_write
import hook_profile_gate
import hook_definitions
import install_hooks
import install_destination
from installer_testing import destination_fixture, installer_env
from stop_hook_testing import assert_stop_observation, review_format_fixture


def setUpModule():
    temporary = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(temporary.cleanup)
    isolated_env = {key: value for key, value in os.environ.items()
                    if not key.startswith("GHOST_ALICE_") and key not in
                    {"CODEX_THREAD_ID", "CODEX_HOME", "CLAUDE_CONFIG_DIR"}}
    isolated_env.update(HOME=temporary.name, USERPROFILE=temporary.name,
                        GHOST_ALICE_SESSION_INTENT_ROOT=str(Path(temporary.name) / "intent-ledger"))
    isolated_env[install_hooks.HOOK_SHARED_DIR_ENV] = str(Path(install_hooks.__file__).parent)
    environment = patch.dict(os.environ, isolated_env, clear=True)
    environment.start()
    unittest.addModuleCleanup(environment.stop)
    # Import-time commands may contain the invoking session's paths. Build the
    # commands this module executes from the isolated source and ledger instead.
    commands = {
        "SESSION_INTENT_COMMAND": install_hooks._session_intent_analyzer_command(platform="claude", output_format="text") + f" # {install_hooks.SESSION_INTENT_MARKER}",
        "STOP_HOOK_COMMAND": install_hooks._claude_stop_hook_command(),
        "STOP_HOOK_COMMAND_CODEX": install_hooks._stop_hook_command("codex"),
        "SESSION_START_COMMAND": install_hooks._session_start_command(platform="claude", output_format="text"),
        "SESSION_START_COMMAND_CODEX": install_hooks._session_start_command(platform="codex", output_format="json"),
    }
    for name, command in commands.items():
        command_patcher = patch.object(install_hooks, name, command)
        command_patcher.start()
        unittest.addModuleCleanup(command_patcher.stop)


def tearDownModule():
    # pytest invokes the xunit module hooks but does not drain unittest's module cleanups.
    unittest.doModuleCleanups()


LEGACY_PROMPT_PENDING_MERGE_ENTRY = {
    "matcher": "",
    "hooks": [{"type": "command", "command": "echo legacy # " + install_hooks.PROMPT_PENDING_MERGE_MARKER}],
}
LEGACY_WEB_SEARCH_ENTRY = {
    "matcher": "",
    "hooks": [{"type": "command", "command": "echo old # [web-search-first]"}],
}
LEGACY_HOOK_REMINDER_ENTRY = {
    "matcher": "",
    "hooks": [{"type": "command", "command": "echo old # " + install_hooks.HOOK_MARKER}],
}


class _FailAfterPartialWrite:
    def __init__(self, handle, error: OSError) -> None:
        self._handle = handle
        self._error = error

    def __enter__(self):
        self._handle.__enter__()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return self._handle.__exit__(exc_type, exc_value, traceback)

    def write(self, value):
        partial_length = max(1, len(value) // 2)
        self._handle.write(value[:partial_length])
        self._handle.flush()
        raise self._error

    def __getattr__(self, name):
        return getattr(self._handle, name)


def _tree_snapshot(root: Path) -> dict[str, tuple[str, bytes | str]]:
    snapshot: dict[str, tuple[str, bytes | str]] = {}
    for candidate in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        relative = candidate.relative_to(root).as_posix()
        if candidate.is_symlink():
            snapshot[relative] = ("symlink", os.readlink(candidate))
        elif candidate.is_dir():
            snapshot[relative] = ("directory", b"")
        else:
            snapshot[relative] = ("file", candidate.read_bytes())
    return snapshot


def _run_hook_command(
    command: str,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    hook_env = env
    if hook_env is None:
        hook_env = os.environ.copy()
        hook_env["GHOST_ALICE_AGENT_VISIBILITY"] = "strict"
    candidates = [
        shutil.which("bash"),
        shutil.which("bash.exe"),
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
    ]
    bash = None
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        if not path.exists():
            continue
        normalized = path.as_posix().lower()
        if normalized.endswith("/windows/system32/bash.exe") or normalized.endswith("/appdata/local/microsoft/windowsapps/bash.exe"):
            continue
        probe = subprocess.run(
            [str(path), "-lc", "printf '%s\\n' ok"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if probe.returncode == 0 and probe.stdout.strip() == "ok":
            bash = str(path)
            break
    if not bash:
        raise unittest.SkipTest("A working Git Bash/POSIX shell is required to execute generated hook commands")
    return subprocess.run(
        [bash, "-lc", command],
        input=input_text,
        env=hook_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _run_reviewed_stop_command(command, input_text, env=None, *, platform="claude", record_review=True):
    """Exercise generated commands against explicitly owned synthetic evidence."""
    from native_transcript import assistant_text_this_turn
    payload = json.loads(input_text)
    text = payload.get("last_assistant_message")
    if text is None:
        entries = [json.loads(row) for row in Path(payload["transcript_path"]).read_text().splitlines()]
        text = assistant_text_this_turn(entries)
    hook_env = {key: value for key, value in (env or os.environ).items()
                if key != "CODEX_THREAD_ID" and not key.startswith("GHOST_ALICE_")}
    hook_env["GHOST_ALICE_AGENT_VISIBILITY"] = (env or {}).get("GHOST_ALICE_AGENT_VISIBILITY", "strict")
    if shared := (env or os.environ).get(install_hooks.HOOK_SHARED_DIR_ENV):
        hook_env[install_hooks.HOOK_SHARED_DIR_ENV] = shared
    payload.setdefault("session_id", "installer-stop")
    with tempfile.TemporaryDirectory() as temporary:
        hook_env['HOME'] = temporary
        hook_env['USERPROFILE'] = temporary
        hook_env['GHOST_ALICE_GHOST_ROOT'] = str(Path(temporary) / '.ghost-alice')
        if payload.get('transcript_path') and platform == 'claude':
            # These synthetic rows need the same explicit owner as the hook.
            entries = [json.loads(row) for row in Path(payload['transcript_path']).read_text().splitlines()]
            transcript = Path(temporary) / 'owned-transcript.jsonl'
            transcript.write_text(''.join(json.dumps(dict(row, sessionId=payload['session_id'])) + '\n'
                for row in entries))
            payload['transcript_path'] = str(transcript)
        review_format_fixture(Path(temporary), platform, text, hook_env,
            session_id=payload["session_id"], record_review=record_review)
        if callable(command):
            with patch.dict(os.environ, hook_env, clear=True), patch.object(
                install_hooks, '_home', return_value=Path(temporary)
            ):
                command = command()
        result = _run_hook_command(command, json.dumps(payload), env=hook_env)
        log = Path(temporary) / '.ghost-alice/session-logs' / platform / payload['session_id'] / 'strict-hook-output.jsonl'
        result.stop_observation = None
        if log.exists():
            for line in log.read_text().splitlines():
                raw = json.loads(json.loads(line)['stdout'])
                if 'stop_notice' in raw:
                    result.stop_observation = raw
        return result


def _run_hook_command_via_cmd(
    command: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    if os.name != "nt":
        raise unittest.SkipTest("cmd.exe is only available on Windows")
    return subprocess.run(
        command,
        shell=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )


def _strict_hook_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["GHOST_ALICE_AGENT_VISIBILITY"] = "strict"
    if extra:
        env.update(extra)
    return env


def _write_session_intent_preflight(
    home: str | Path,
    platform: str,
    session_id: str,
    *,
    semantic_delta: bool = True,
    event_id: str = "evt-current",
    input_digest: str = "sha256:test",
    input_char_count: int = 4,
    session_intent_root: str | Path | None = None,
) -> None:
    root = Path(session_intent_root) if session_intent_root is not None else Path(home) / ".ghost-alice" / "session-intent"
    session_dir = root / platform / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    state_path = session_dir / "intent-state.json"
    current_goal = "semantic intent recorded" if semantic_delta else ""
    acceptance_criteria = [
        {
            "id": "test-semantic-delta",
            "summary": "semantic delta is recorded for this turn",
            "source": "interpreted-as",
        }
    ] if semantic_delta else []
    state_path.write_text(
        json.dumps({
            "schema_version": "session-intent-ledger.v1",
            "platform": platform,
            "session_id": session_id,
            "current_goal": current_goal,
            "constraints": [],
            "non_goals": [],
            "open_questions": [],
            "acceptance_criteria": acceptance_criteria,
            "decisions": [],
            "intake_status": "observed",
        }, indent=2)
        + "\n",
        encoding="utf-8",
    )
    events_path = session_dir / "intent-events.jsonl"
    events_path.write_text(
        json.dumps({
            "ts": "2026-01-01T00:00:00Z",
            "event": "input-observed",
            "platform": platform,
            "session_id": session_id,
            "source": "hook",
            "event_id": event_id,
            "input_digest": input_digest,
            "input_char_count": input_char_count,
        })
        + "\n",
        encoding="utf-8",
    )
    if semantic_delta:
        with events_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps({
                    "ts": "2026-01-01T00:00:01Z",
                    "event": "semantic-delta-recorded",
                    "platform": platform,
                    "session_id": session_id,
                    "source": "agent",
                    "intent_delta_digest": "sha256:semantic-delta",
                    "delta_keys": ["current_goal"],
                })
                + "\n"
            )
    pointer_path = root / platform / "current-session.json"
    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    pointer_path.write_text(
        json.dumps({
            "schema_version": "session-intent-current.v1",
            "platform": platform,
            "session_id": session_id,
            "state_path": str(state_path),
            "updated_at": "2026-01-01T00:00:00Z",
        }, indent=2)
        + "\n",
        encoding="utf-8",
    )


def _minimal_visibility_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["GHOST_ALICE_AGENT_VISIBILITY"] = "minimal"
    if extra:
        env.update(extra)
    return env


def _visible_and_runner_payload_text(command: str) -> str:
    """Return visible command text plus one decoded hook_profile_gate payload."""
    texts = [command]
    try:
        parts = shlex.split(command)
    except ValueError:
        return "\n".join(texts)
    if "run" in parts:
        run_index = parts.index("run")
        payload_indexes = (run_index + 2, run_index + 3)
        for payload_index in payload_indexes:
            if len(parts) <= payload_index:
                continue
            try:
                decoded = base64.urlsafe_b64decode(parts[payload_index].encode("ascii")).decode("utf-8")
            except Exception:
                continue
            if decoded:
                texts.append(decoded)
                break
    return "\n".join(texts)


VERSIONED_HOMEBREW_PYTHON = "/opt/homebrew/opt/python@3.14/bin/python3.14"


def _make_node_executable(node: Path) -> None:
    if os.name != "nt":
        node.chmod(node.stat().st_mode | 0o100)


def _expected_ghost_alice_skill_names() -> list[str]:
    names = install_hooks._discover_ghost_alice_skill_names_from_catalog()
    if not names:
        raise AssertionError("Ghost-ALICE skill catalog discovery returned no skills")
    return names


class TestHookProfileGateWindowsCommandCompatibility(unittest.TestCase):
    def test_dispatcher_command_uses_dynamic_node_runtime_sentinel(self):
        with tempfile.TemporaryDirectory() as temp_home:
            root = Path(temp_home)
            selected_node = root / "versioned-runtime" / ("node.exe" if os.name == "nt" else "node")
            selected_node.parent.mkdir(parents=True, exist_ok=True)
            selected_node.write_text("# selected node\n", encoding="utf-8")
            _make_node_executable(selected_node)

            for platform in ("claude", "codex"):
                with self.subTest(platform=platform):
                    command = install_hooks._dispatcher_hook_command(platform, "PreToolUse", selected_node)

                    # The dispatcher reads only the platform and the event.
                    for unread in ("--hook", "--marker", "--session-intent-root"):
                        self.assertNotIn(unread, command)
                    self.assertTrue(
                        command.startswith(
                            install_hooks._quote_command_arg(
                                install_hooks.runtime_config.HOOK_NODE_SENTINEL
                            )
                        )
                    )
                    self.assertNotIn(selected_node.as_posix(), command)

    def test_dynamic_node_command_requires_the_profile_gate_runner(self):
        command = (
            f'"{install_hooks.runtime_config.HOOK_NODE_SENTINEL}" '
            '"C:/managed/ghost-alice-hook.mjs" --platform codex'
        )

        with (
            patch.object(install_hooks, "_resolve_hook_runner_script", return_value=""),
            self.assertRaisesRegex(RuntimeError, "dynamic Node hook command requires"),
        ):
            install_hooks._hook_runner_command(
                "tool-checkpoint",
                command,
                "[tool-checkpoint] pre-tool-check",
                platform_key="codex",
            )

    def test_installer_prefers_codex_configured_node_over_path_node(self):
        """The generated hook command must use the runtime trusted by the gate."""
        with tempfile.TemporaryDirectory() as temp_home:
            root = Path(temp_home)
            configured_node = root / "codex-runtime" / ("node.exe" if os.name == "nt" else "node")
            configured_node.parent.mkdir(parents=True, exist_ok=True)
            configured_node.write_text("# configured node\n", encoding="utf-8")
            _make_node_executable(configured_node)
            path_node = root / "path-runtime" / ("node.exe" if os.name == "nt" else "node")
            path_node.parent.mkdir(parents=True, exist_ok=True)
            path_node.write_text("# path node\n", encoding="utf-8")
            _make_node_executable(path_node)
            config_toml = root / ".codex" / "config.toml"
            config_toml.parent.mkdir(parents=True, exist_ok=True)
            config_toml.write_text(
                "[mcp_servers.node_repl.env]\n"
                f"NODE_REPL_NODE_PATH = {json.dumps(configured_node.as_posix())}\n",
                encoding="utf-8",
            )

            with (
                patch.object(install_hooks, "_home", return_value=root),
                patch.object(install_hooks, "_resolve_codex_config_toml", return_value=config_toml),
                patch.object(install_hooks.shutil, "which", return_value=str(path_node)),
                patch.dict(
                    os.environ,
                    {"GHOST_ALICE_NODE": "", "NODE_REPL_NODE_PATH": ""},
                    clear=False,
                ),
            ):
                selected = install_hooks._resolve_node_runtime("codex")

        self.assertEqual(Path(selected).resolve(), configured_node.resolve())

    def test_installer_preserves_path_node_priority_for_claude(self):
        """Claude hooks stay independent from a concurrently installed Codex runtime."""
        with tempfile.TemporaryDirectory() as temp_home:
            root = Path(temp_home)
            configured_node = root / "codex-runtime" / ("node.exe" if os.name == "nt" else "node")
            configured_node.parent.mkdir(parents=True, exist_ok=True)
            configured_node.write_text("# configured node\n", encoding="utf-8")
            _make_node_executable(configured_node)
            path_node = root / "path-runtime" / ("node.exe" if os.name == "nt" else "node")
            path_node.parent.mkdir(parents=True, exist_ok=True)
            path_node.write_text("# path node\n", encoding="utf-8")
            _make_node_executable(path_node)
            config_toml = root / ".codex" / "config.toml"
            config_toml.parent.mkdir(parents=True, exist_ok=True)
            config_toml.write_text(
                "[mcp_servers.node_repl.env]\n"
                f"NODE_REPL_NODE_PATH = {json.dumps(configured_node.as_posix())}\n",
                encoding="utf-8",
            )

            with (
                patch.object(install_hooks, "_home", return_value=root),
                patch.object(install_hooks, "_resolve_codex_config_toml", return_value=config_toml),
                patch.object(install_hooks.shutil, "which", return_value=str(path_node)),
                patch.dict(
                    os.environ,
                    {"GHOST_ALICE_NODE": "", "NODE_REPL_NODE_PATH": ""},
                    clear=False,
                ),
            ):
                selected = install_hooks._resolve_node_runtime("claude")

        self.assertEqual(Path(selected).resolve(), path_node.resolve())

    def test_wrapped_command_validation_strips_marker_comment(self):
        command = f'"{sys.executable}" -c "import sys; sys.exit(0)" # [hook-reminder] AGENTS.md'

        argv = hook_profile_gate._validate_shell_command(command)

        self.assertNotIn("#", argv)
        self.assertNotIn("[hook-reminder]", argv)
        self.assertNotIn("AGENTS.md", argv)

    def test_main_ignores_outer_marker_args_from_windows_shell(self):
        with tempfile.TemporaryDirectory() as owned, patch.dict(os.environ, {"GHOST_ALICE_GHOST_ROOT":str(Path(owned)/"ghost")}):
            command = f'"{sys.executable}" -c "import sys; sys.exit(0)"'
            payload = base64.urlsafe_b64encode(command.encode("utf-8")).decode("ascii")

            with self.assertRaises(SystemExit) as cm:
                hook_profile_gate.main([
                    "run",
                    "prompt",
                    payload,
                    "#",
                    "[hook-reminder]",
                    "AGENTS.md",
                ])

            self.assertEqual(cm.exception.code, 0)



class TestMessageLanguage(unittest.TestCase):
    def test_dispatcher_does_not_own_session_intent_or_io_trace_writers(self):
        dispatcher = Path(install_hooks.__file__).with_name("ghost-alice-hook.mjs")
        source = dispatcher.read_text(encoding="utf-8")

        self.assertNotIn("function recordSessionIntent", source)
        self.assertNotIn("recordSessionIntent(", source)
        self.assertNotIn("function recordIoTrace", source)
        self.assertNotIn("recordIoTrace(", source)
        self.assertNotIn("ioTraceLogPath", source)

    def test_generated_hook_messages_use_bridge_labels(self):
        for command, env in (
            (install_hooks.SESSION_INTENT_COMMAND, None),
            (install_hooks.SESSION_START_COMMAND, None),
        ):
            result = _run_hook_command(command, env=env)
            self.assertEqual(result.returncode, 0)
            if command == install_hooks.SESSION_START_COMMAND:
                self.assertIn("merge-companion", result.stdout)
                self.assertNotIn("Internal instruction:", result.stdout)
                continue
            self.assertIn("Internal instruction:", result.stdout)
            self.assertIn("For the human user:", result.stdout)
            self.assertIn("Tech:", result.stdout)

    def test_session_intent_hook_command_uses_fixed_root_for_fresh_installation(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ,
                {"HOME":home,"CODEX_HOME":home+"/.codex","GHOST_ALICE_SESSION_INTENT_ROOT":""}):
            command = install_hooks._session_intent_analyzer_command(platform="codex", output_format="json")
        parts = shlex.split(command)

        self.assertIn("--root", parts)
        root = Path(parts[parts.index("--root") + 1])
        self.assertEqual(root, Path(home) / '.ghost-alice/session-intent')

    def test_default_hook_shared_dir_uses_runtime_core(self):
        with tempfile.TemporaryDirectory() as temp_home:
            env = {
                "HOME": temp_home,
                install_hooks.HOOK_SHARED_DIR_ENV: "",
                "GHOST_ALICE_RUNTIME_SHARED_DIR": "",
            }
            with patch.dict(os.environ, env, clear=False):
                shared = install_hooks._hook_shared_dir_for_platform("codex")

        self.assertEqual(shared, Path(temp_home) / ".ghost-alice" / "runtime" / "current" / "_shared")

    def test_claude_codex_tool_checkpoint_entries_use_dispatcher(self):
        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                command = _visible_and_runner_payload_text(
                    install_hooks._entry_command(
                        install_hooks._platform_tool_checkpoint_entry(platform, "PreToolUse")
                    )
                )
                self.assertIn("ghost-alice-hook.mjs", command)
                self.assertIn("--event PreToolUse", command)
                self.assertIn(f"--platform {platform}", command)

    def test_reminder_texts_hold_only_live_instructions(self):
        # The task-router reminder is retired; its text has no reader.
        data = json.loads(Path(install_hooks.__file__).with_name("reminder_texts.json").read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"session-intent", "tool-checkpoint"})

    def test_session_intent_reminder_preserves_receipt_and_data_minimization(self):
        self.assertIn("digest-only intake", install_hooks.SESSION_INTENT_INTERNAL)
        self.assertIn("only when it affects a decision or a semantic update", install_hooks.SESSION_INTENT_INTERNAL)
        self.assertIn("using the exact session metadata", install_hooks.SESSION_INTENT_INTERNAL)
        self.assertIn("exclude raw prompts, conversation/tool output, system instructions and secrets", install_hooks.SESSION_INTENT_INTERNAL)

    def test_completion_reminder_delegates_evidence_review_and_preserves_original_time(self):
        self.assertIn("Core authenticates", install_hooks.STOP_HOOK_INTERNAL)
        self.assertIn("follows verification-before-completion", install_hooks.STOP_HOOK_INTERNAL)
        self.assertIn("retains unchanged evidence at its original source and time", install_hooks.STOP_HOOK_INTERNAL)
        self.assertIn("Printed skill or trace fields do not establish evidence", install_hooks.STOP_HOOK_INTERNAL)

    def test_claude_stop_records_printed_skill_markers_without_evidence_as_unaccepted(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            transcript = Path(temp_dir) / "transcript.jsonl"
            transcript.write_text(
                "\n".join([
                    json.dumps({
                        "type": "user",
                        "message": {"role": "user", "content": "Tell me the current status."},
                    }),
                    json.dumps({
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{
                                "type": "text",
                                "text": "[completion-check]\n- verification-before-completion: done\n- skill-call: verification-before-completion (this turn)",
                            }],
                        },
                    }),
                ])
                + "\n",
                encoding="utf-8",
            )
            result = _run_reviewed_stop_command(
                install_hooks.STOP_HOOK_COMMAND,
                input_text=json.dumps({"transcript_path": str(transcript)}),
            )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        assert_stop_observation(self, payload, issue='claim-evidence-map', repair_target='completion_metadata')

    def test_claude_stop_observes_unreviewed_answer_without_retry_or_answer_replay(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            transcript = Path(temp_dir) / "transcript.jsonl"
            transcript.write_text(
                "\n".join([
                    json.dumps({
                        "type": "user",
                        "message": {"role": "user", "content": "Summarize two papers."},
                    }),
                    json.dumps({
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{
                                "type": "text",
                                "text": (
                                    "Paper A summary.\n\n"
                                    "[completion-check]\n"
                                    "- acceptance-criteria:\n"
                                    "  - c1: cite two papers [source: user-said]\n"
                                    "- claim-evidence-map:\n"
                                    "  - claim: two papers cited\n"
                                    "    criterion: c1\n"
                                    "    evidence: search result\n"
                                    "    verdict: pass\n"
                                    "- unverified:\n"
                                    "  - none\n"
                                    "- evidence: search result"
                                ),
                            }],
                        },
                    }),
                ])
                + "\n",
                encoding="utf-8",
            )
            # Stop records the unreviewed body; it cannot hold or regenerate the host's answer.
            headless_env = {**os.environ, "GHOST_ALICE_AGENT_VISIBILITY": "strict", "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}
            result = _run_reviewed_stop_command(
                install_hooks.STOP_HOOK_COMMAND,
                input_text=json.dumps({"transcript_path": str(transcript)}),
                env=headless_env,
                record_review=False,
            )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        observed = assert_stop_observation(self, payload, issue='assessment-required')
        self.assertIsNotNone(observed['repair_target'])
        self.assertNotIn('Paper A summary', observed['body_issue'])

    def test_claude_stop_hook_allows_actual_verification_skill_load(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            transcript = Path(temp_dir) / "transcript.jsonl"
            transcript.write_text(
                "\n".join([
                    json.dumps({
                        "type": "user",
                        "message": {"role": "user", "content": "Tell me the current status."},
                    }),
                    json.dumps({
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{
                                "type": "tool_use",
                                "name": "Skill",
                                "input": {"skill": "verification-before-completion"},
                            }],
                        },
                    }),
                    json.dumps({
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{
                                "type": "text",
                                "text": (
                                    "[completion-check]\n"
                                    "- acceptance-criteria:\n"
                                    "  - crit-a: aligned work [source: system-doc]\n"
                                    "- claim-evidence-map:\n"
                                    "  - claim: did the thing\n"
                                    "    criterion: crit-a\n"
                                    "    evidence: ran cmd 3/3 OK\n"
                                    "    verdict: pass\n"
                                    "- unverified:\n"
                                    "  - none\n"
                                    "- evidence: ran cmd"
                                ),
                            }],
                        },
                    }),
                ])
                + "\n",
                encoding="utf-8",
            )
            result = _run_reviewed_stop_command(
                install_hooks.STOP_HOOK_COMMAND,
                input_text=json.dumps({"transcript_path": str(transcript)}),
            )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload.get("continue"), True)
        self.assertNotIn("decision", payload)

    def test_claude_stop_keeps_invalid_completion_body_unaccepted(self):
        # Loading a skill cannot authenticate an incomplete completion body.
        with tempfile.TemporaryDirectory() as temp_dir:
            transcript = Path(temp_dir) / "transcript.jsonl"
            transcript.write_text(
                "\n".join([
                    json.dumps({
                        "type": "user",
                        "message": {"role": "user", "content": "Tell me the current status."},
                    }),
                    json.dumps({
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{
                                "type": "tool_use",
                                "name": "Skill",
                                "input": {"skill": "verification-before-completion"},
                            }],
                        },
                    }),
                    json.dumps({
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{
                                "type": "text",
                                "text": "Work complete.\n[completion-check]\n- verification-before-completion: done\n- skill-call: verification-before-completion (this turn)",
                            }],
                        },
                    }),
                ])
                + "\n",
                encoding="utf-8",
            )
            result = _run_reviewed_stop_command(
                install_hooks.STOP_HOOK_COMMAND,
                input_text=json.dumps({"transcript_path": str(transcript)}),
            )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        assert_stop_observation(self, payload, issue='claim-evidence-map', repair_target='completion_metadata')

    def test_claude_stop_hook_validates_only_final_response(self):
        # AskUserQuestion answers and tool results arrive as tool_result rows, not prompt rows that open a turn, and do not reset the turn boundary. Validate only the final response in the span; earlier completion-checks cannot establish its closure.
        with tempfile.TemporaryDirectory() as temp_dir:
            transcript = Path(temp_dir) / "transcript.jsonl"
            transcript.write_text(
                "\n".join([
                    json.dumps({"type": "user", "message": {"role": "user", "content": "Do it."}}),
                    json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                        {"type": "tool_use", "name": "Skill",
                         "input": {"skill": "verification-before-completion"}}]}}),
                    # earlier response carries an INVALID completion-check (a claim without evidence)
                    json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                        {"type": "text", "text": (
                            "[completion-check]\n"
                            "- acceptance-criteria:\n"
                            "  - c1: stale [source: system-doc]\n"
                            "- claim-evidence-map:\n"
                            "  - claim: stale\n"
                            "    criterion: c1\n"
                            "    verdict: pass\n"
                            "- unverified:\n"
                            "  - none")}]}}),
                    # An AskUserQuestion answer returns as a tool_result row of type user, not a prompt row that opens a turn.
                    json.dumps({"type": "user", "message": {"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": "abc", "content": "option A"}]}}),
                    # FINAL response: a fully valid completion-check
                    json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                        {"type": "text", "text": (
                            "[completion-check]\n"
                            "- acceptance-criteria:\n"
                            "  - crit-a: aligned [source: system-doc]\n"
                            "- claim-evidence-map:\n"
                            "  - claim: did the thing\n"
                            "    criterion: crit-a\n"
                            "    evidence: ran cmd 3/3 OK\n"
                            "    verdict: pass\n"
                            "- unverified:\n"
                            "  - none\n"
                            "- evidence: ran cmd")}]}}),
                ]) + "\n",
                encoding="utf-8",
            )
            result = _run_reviewed_stop_command(
                install_hooks.STOP_HOOK_COMMAND,
                input_text=json.dumps({"transcript_path": str(transcript)}),
            )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        assert_stop_observation(self, payload)

    def test_claude_stop_hook_allows_explanatory_final_response_without_completion_check(self):
        # An authenticated explanatory response remains distinct from a completion submission.
        with tempfile.TemporaryDirectory() as temp_dir:
            transcript = Path(temp_dir) / "transcript.jsonl"
            transcript.write_text(
                "\n".join([
                    json.dumps({"type": "user", "message": {"role": "user", "content": "Explain both options."}}),
                    json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                        {"type": "text", "text": "Here are the two options. The first is gate wiring, and the second is install safety. Choose the direction."}]}}),
                ]) + "\n",
                encoding="utf-8",
            )
            result = _run_reviewed_stop_command(
                install_hooks.STOP_HOOK_COMMAND,
                input_text=json.dumps({"transcript_path": str(transcript)}),
            )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        assert_stop_observation(self, payload)

    def test_claude_stop_passes_closure_prose_without_a_control_block(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            transcript = Path(temp_dir) / "transcript.jsonl"
            transcript.write_text(
                "\n".join([
                    json.dumps({"type": "user", "message": {"role": "user", "content": "Fix it."}}),
                    json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                        {"type": "text", "text": "The requested change is complete and tests pass."}]}}),
                ]) + "\n",
                encoding="utf-8",
            )
            result = _run_reviewed_stop_command(
                install_hooks.STOP_HOOK_COMMAND,
                input_text=json.dumps({"transcript_path": str(transcript)}),
                record_review=False,
            )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        assert_stop_observation(self, payload)

    def test_internal_instruction_lines_are_english_only(self):
        for command in (
            install_hooks.SESSION_INTENT_COMMAND,
            install_hooks.SESSION_START_COMMAND,
        ):
            result = _run_hook_command(command)
            self.assertEqual(result.returncode, 0)
            internal_lines = [
                line for line in result.stdout.splitlines()
                if line.startswith("Internal instruction:")
            ]
            if command == install_hooks.SESSION_START_COMMAND:
                self.assertIn("merge-companion", result.stdout)
                self.assertFalse(internal_lines)
                self.assertIsNone(re.search(r"[\uac00-\ud7a3]", result.stdout))
            else:
                self.assertTrue(internal_lines)
            for line in internal_lines:
                self.assertIsNone(re.search(r"[\uac00-\ud7a3]", line))

    def test_tool_checkpoint_runtime_hook_uses_concise_enforced_instruction(self):
        """The hook points to one field owner and still runs through its host command."""
        instruction = install_hooks.TOOL_CHECKPOINT_INTERNAL
        self.assertIn("common contract's io-trace Transparency Rule", instruction)
        self.assertNotIn('rejected-alternatives', instruction)
        contract = (Path(__file__).resolve().parents[1] / 'platforms/common-governance.md').read_text()
        for field in ('intent', 'why', 'stage: before-tool', 'contract-ref', 'contract-check'):
            self.assertIn(field, contract)
        result = _run_hook_command(install_hooks.TOOL_CHECKPOINT_COMMAND, env=_strict_hook_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(instruction, result.stdout)

    def test_dispatcher_install_keeps_only_the_dispatcher(self):
        # The dispatcher imports nothing and keeps no state; the reminder's snapshot module and text copy and
        # the checkpoint surface state that 8a5e388 stopped writing are retired.
        prev_home = os.environ.get("HOME")
        with tempfile.TemporaryDirectory() as temp_home:
            os.environ["HOME"] = temp_home
            try:
                hooks_dir = Path(temp_home) / ".ghost-alice" / "hooks"
                hooks_dir.mkdir(parents=True)
                for retired in ("session_intent_snapshot.mjs", "reminder_texts.json", "tool-checkpoint-surface-state.json"):
                    (hooks_dir / retired).write_text("old copy\n", encoding="utf-8")
                install_hooks._ensure_hook_dispatcher_installed()
                self.assertEqual(sorted(path.name for path in hooks_dir.iterdir()), ["ghost-alice-hook.mjs"])
            finally:
                if prev_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = prev_home

class TempHomeTestCase(unittest.TestCase):
    """Base class that uses a temporary home directory for each test."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp_dir = temporary.name
        self.fake_home = Path(self.temp_dir)
        env = installer_env(self.fake_home)
        env[install_hooks.HOOK_SHARED_DIR_ENV] = str(Path(install_hooks.__file__).parent)
        environment = patch.dict(os.environ, env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def _create_platform_dir(self, platform: str) -> Path:
        """Create a test platform directory."""
        config_dir = self.fake_home / f".{platform}"
        config_dir.mkdir(parents=True, exist_ok=True)
        return config_dir

    def _config_file(self, platform: str) -> Path:
        """Return the hook config file path for a platform."""
        return install_hooks.PLATFORMS[platform]["hook_file"]()

    def _symlink_file_or_skip(self, link: Path, target: Path) -> None:
        try:
            link.symlink_to(target)
        except (NotImplementedError, OSError) as error:
            self.skipTest(f"file symlinks unavailable: {error}")

    def _codex_config_toml(self) -> Path:
        return self.fake_home / ".codex" / "config.toml"

    def _write_settings(self, platform: str, data: dict) -> Path:
        """Write a test hook config file."""
        config_dir = self._create_platform_dir(platform)
        settings_file = self._config_file(platform)
        config_dir = settings_file.parent
        config_dir.mkdir(parents=True, exist_ok=True)
        with open(settings_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        return settings_file

    def _read_settings(self, platform: str) -> dict:
        """Read and return the hook config file for a platform."""
        settings_file = self._config_file(platform)
        with open(settings_file, "r", encoding="utf-8") as f:
            return json.load(f)

    def _create_runtime_shared_dir(self, shared: Path | None = None) -> Path:
        """Create an installed _shared fixture referenced by hook commands."""
        if shared is None:
            shared = self.fake_home / ".agents" / "skills" / "_shared"
        shared.mkdir(parents=True, exist_ok=True)
        for name in (
            "pending_merge_precheck_hook.py",
            "session_intent_analyzer_hook.py",
            "claude_stop_verification_hook.py",
            "hook_profile_gate.py",
            "io_trace_hook.py",
        ):
            (shared / name).write_text("# fixture\n", encoding="utf-8")
        return shared

    def _write_codex_node_runtime(self) -> Path:
        """Create a fake Codex-managed node runtime path in config.toml."""
        node = self.fake_home / "codex-runtime" / "bin" / ("node.exe" if os.name == "nt" else "node")
        node.parent.mkdir(parents=True, exist_ok=True)
        node.write_text("# fake node\n", encoding="utf-8")
        _make_node_executable(node)
        config_toml = self._codex_config_toml()
        config_toml.parent.mkdir(parents=True, exist_ok=True)
        config_toml.write_text(
            "[mcp_servers.node_repl.env]\n"
            f"NODE_REPL_NODE_PATH = {json.dumps(node.as_posix())}\n",
            encoding="utf-8",
        )
        return node

    def _create_addon_source(self, skill_name: str = "demo-addon") -> Path:
        """Create a manifest-verified addon source with one Claude skill target."""
        source = self.fake_home / "addon-source"
        addon_dir = source / "addons" / skill_name
        skill_dir = addon_dir / "skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            "---\n"
            f"name: {skill_name}\n"
            'description: "Fixture addon skill."\n'
            "---\n",
            encoding="utf-8",
        )
        (source / "addons-manifest.json").write_text(
            json.dumps({
                "manifest_version": 1,
                "addons": [{
                    "id": skill_name,
                    "path": f"addons/{skill_name}",
                    "min_core_version": "0.1.0",
                    "tags": ["test"],
                }],
            }),
            encoding="utf-8",
        )
        (addon_dir / "addon.json").write_text(
            json.dumps({
                "addon_version": "0.1.0",
                "addon_id": skill_name,
                "skills": [{
                    "name": skill_name,
                    "source": "skill",
                    "skill_dir": "skill",
                }],
                "platforms": ["claude"],
                "depends_on_core": [],
                "secrets": [],
            }),
            encoding="utf-8",
        )
        return source


class TestObservedInstallation(TempHomeTestCase):
    def test_dangling_hook_settings_are_unknown_to_cleanup_not_absent(self):
        from installer import transaction
        path = install_hooks.PLATFORMS['codex']['hook_file']()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(path.with_name('missing-hooks.json'))
        with self.assertRaises(FileNotFoundError):
            install_hooks.installed_hook_ledger_roots('codex')
        observed = transaction.installed_ledger_locations()
        self.assertIn('codex', observed.unavailable_hosts)

    def _write_legacy_roots(self, platform, *roots, flag="--root"):
        commands = []
        for root in roots:
            payload = base64.urlsafe_b64encode(
                f'python3 ledger.py {flag} {shlex.quote(str(root))}'.encode()).decode()
            commands.append({"type": "command", "command":
                f'python3 {shlex.quote(str(Path(install_hooks.__file__).with_name("hook_profile_gate.py")))} '
                f'run session-intent {platform} {payload}'})
        self._write_settings(platform, {"hooks": {"UserPromptSubmit": [{"hooks": commands}]}})

    def test_partial_config_is_observed_without_environment_or_destination_defaults(self):
        configured = {"project_root": str(self.fake_home / "project"),
                      "ledger_root": str(self.fake_home / "configured-ledger")}
        install_hooks.runtime_config.save_config({"install_locations": {"codex": configured}})
        with patch.dict(os.environ, {"GHOST_ALICE_SESSION_INTENT_ROOT": str(self.fake_home / "override"),
                                     "GHOST_ALICE_CORE_ROOT": str(self.fake_home / "source")}):
            for roots in (("old-one",), ("old-one", "old-two")):
                with self.subTest(roots=roots):
                    actual_roots = {str(self.fake_home / root) for root in roots}
                    self._write_legacy_roots("codex", *actual_roots)
                    self.assertEqual(install_hooks.observed_installation("codex"), configured)
                    self.assertEqual(install_hooks.installed_hook_ledger_roots("codex"), actual_roots)

    def test_managed_hook_supplies_only_the_missing_ledger_field(self):
        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                root = str(self.fake_home / platform / "legacy ledger")
                self._write_legacy_roots(platform, root)
                self.assertEqual(install_hooks.installed_hook_ledger_roots(platform), {root})
                self.assertEqual(install_hooks.observed_installation(platform), {"ledger_root": root})
                configured = {"core_source_root": str(self.fake_home / "source")}
                install_hooks.runtime_config.save_config({"install_locations": {platform: configured}})
                self.assertEqual(install_hooks.observed_installation(platform),
                                 dict(configured, ledger_root=root))
                self.assertEqual(install_hooks.runtime_config.load_config()["install_locations"][platform],
                                 configured)

    def test_absent_installation_remains_empty_despite_explicit_environment(self):
        with patch.dict(os.environ, {"GHOST_ALICE_SESSION_INTENT_ROOT": str(self.fake_home / "override"),
                                     "GHOST_ALICE_CORE_ROOT": str(self.fake_home / "source")}):
            self.assertEqual(install_hooks.installed_hook_ledger_roots("codex"), set())
            self.assertEqual(install_hooks.observed_installation("codex"), {})

    def test_hook_roots_include_legacy_and_bound_managed_commands_only(self):
        legacy_root = str(self.fake_home / "legacy ledger")
        bound_root = str(self.fake_home / "bound" / "ledger")
        self._write_legacy_roots("codex", legacy_root, flag="--session-intent-root")
        settings = self._read_settings("codex")
        commands = settings["hooks"]["UserPromptSubmit"][0]["hooks"]
        binding = install_destination.encode_binding({"schema_version": "ghost-alice-hook-binding.v1",
            "destination": destination_fixture(self.fake_home / "bound", ledger_root=bound_root)})
        args = hook_definitions.encode_hook_runner_args("session-receipt",
            f'python3 ledger.py --root {shlex.quote(str(self.fake_home / "payload-root"))}', "codex", binding)
        commands.extend([
            {"type": "command", "command": shlex.join([
                "python3", str(Path(install_hooks.__file__).with_name("hook_profile_gate.py")), *args])},
            {"type": "command", "command": f'python3 ledger.py --root {shlex.quote(str(self.fake_home / "unmanaged"))}'}])
        self._write_settings("codex", settings)
        self.assertEqual(install_hooks.installed_hook_ledger_roots("codex"), {legacy_root, bound_root})

    def test_hook_root_read_failures_are_not_reported_as_absence(self):
        path = self._write_settings("codex", {})
        for content in ('{', '[]', '{"hooks": []}'):
            with self.subTest(content=content):
                path.write_text(content)
                with self.assertRaises(ValueError) as caught:
                    install_hooks.installed_hook_ledger_roots("codex")
                self.assertIn(str(path), str(caught.exception))
        path.write_bytes(b'\xff')
        with self.assertRaises(UnicodeError) as caught:
            install_hooks.installed_hook_ledger_roots('codex')
        self.assertIn(str(path), str(caught.exception))
        self.assertEqual(install_hooks.installed_hook_ledger_roots('codex', strict=False), set())
        path.write_text('[]')
        with self.assertRaises(ValueError):
            install_hooks.installed_hook_ledger_roots('codex', strict=False)
        path.write_text('{')
        self.assertEqual(install_hooks.observed_installation("codex", strict=False), {})
        path.unlink()
        path.mkdir()
        with self.assertRaises(OSError) as caught:
            install_hooks.installed_hook_ledger_roots("codex")
        self.assertIn(str(path), str(caught.exception))
        self.assertEqual(install_hooks.observed_installation("codex", strict=False), {})

    def test_bad_config_does_not_hide_actual_fixed_or_nonfixed_hooks(self):
        from installer import transaction
        import install_transaction
        ghost = install_destination.ghost_root(self.fake_home)
        ghost.mkdir(parents=True, exist_ok=True)
        fixed, nonfixed = (ghost / 'session-intent').resolve(), (self.fake_home / 'old-ledger').resolve()
        self._write_legacy_roots('codex', fixed)
        self._write_legacy_roots('claude', nonfixed)
        config = ghost / 'config.json'
        for contents in ('{', '{"retired_ledger_roots": null}', '{"retired_ledger_roots": [7]}',
                         '{"install_locations": []}', '{"install_locations": {"claude": {"ledger_root": []}}}'):
            with self.subTest(contents=contents):
                config.write_text(contents)
                observed = transaction.installed_ledger_locations(ghost_root=ghost)
                self.assertEqual(set(observed.roots), {fixed, nonfixed})
                self.assertEqual(observed.roots[fixed]['state'], 'fixed')
                self.assertEqual(observed.unavailable_hosts, {})
                whole_file = contents != '{"install_locations": {"claude": {"ledger_root": []}}}'
                self.assertEqual(bool(observed.observation_errors), whole_file)
                self.assertEqual(set(observed.host_config_errors), set() if whole_file else {'claude'})
                with patch.object(install_transaction, '_require_lock'):
                    retained = transaction.retain_record_source_writers(ghost, observed)
                self.assertNotIn('codex', retained.blocked_hosts)
                self.assertIn(str(nonfixed), retained.blocked_hosts['claude'])
                self.assertEqual(bool(retained.errors), whole_file)

    def test_inactive_host_config_error_keeps_independent_fixed_hooks_detachable(self):
        from installer import transaction
        import install_lock
        ghost = install_destination.ghost_root(self.fake_home)
        fixed = (ghost / 'session-intent').resolve()
        self._write_legacy_roots('claude', fixed)
        install_hooks.runtime_config.save_config({'install_locations': {'codex': 'not-an-object'}})
        observed = transaction.installed_ledger_locations(ghost_root=ghost)
        self.assertEqual(observed.observation_errors, {})
        self.assertEqual(observed.unavailable_hosts, {})
        self.assertEqual(set(observed.host_config_errors), {'codex'})
        self.assertEqual(observed.hook_roots['codex'], ())
        self.assertEqual(observed.active_config_errors, {})
        with install_lock.command_lock(ghost / 'install.lock', owner='installer:test'):
            retained = transaction.retain_record_source_writers(ghost, observed)
        self.assertEqual(retained.errors, {})
        self.assertEqual(retained.blocked_hosts, {})

    def test_host_config_and_hook_errors_keep_separate_causes_and_hold_only_that_host(self):
        from installer import transaction
        import install_lock
        ghost = install_destination.ghost_root(self.fake_home)
        install_hooks.runtime_config.save_config({'install_locations': {'codex': 'not-an-object'}})
        path = self._write_settings('codex', {'hooks': None})
        observed = transaction.installed_ledger_locations(ghost_root=ghost)
        self.assertEqual(observed.observation_errors, {})
        self.assertIn('must be an object', observed.host_config_errors['codex'])
        self.assertIn(str(path), observed.unavailable_hosts['codex'])
        with install_lock.command_lock(ghost / 'install.lock', owner='installer:test'):
            retained = transaction.retain_record_source_writers(ghost, observed)
        self.assertEqual(retained.errors, {})
        self.assertEqual(set(retained.blocked_hosts), {'codex'})
        self.assertIn('must be an object', '; '.join(retained.blocked_hosts['codex'].values()))
        self.assertIn(str(path), '; '.join(retained.blocked_hosts['codex'].values()))

    def test_whole_config_failure_leaves_hook_classification_unconfirmed(self):
        from installer import transaction
        import installed_payload
        import install_lock
        ghost = install_destination.ghost_root(self.fake_home)
        old = (self.fake_home / 'old-source').resolve()
        ledger = old / 'session-intent'
        self._write_legacy_roots('claude', ledger)
        with install_lock.command_lock(ghost / 'install.lock', owner='installer:test'):
            installed_payload.update(ghost, {'source': {'root': str(old), 'commit': 'old'}})
        (ghost / 'config.json').write_text('{')
        observed = transaction.installed_ledger_locations(ghost_root=ghost)
        self.assertEqual(observed.roots[ledger]['state'], 'unconfirmed')
        self.assertEqual(observed.roots[ledger]['source_root'], old)

    def test_bad_config_and_unreadable_hooks_keep_both_original_causes(self):
        from installer import transaction
        import install_transaction
        ghost = install_destination.ghost_root(self.fake_home)
        ghost.mkdir(parents=True, exist_ok=True)
        config = ghost / 'config.json'
        config.write_text('{')
        path = self._write_settings('codex', {'hooks': None})
        observed = transaction.installed_ledger_locations(ghost_root=ghost)
        with patch.object(install_transaction, '_require_lock'):
            retained = transaction.retain_record_source_writers(ghost, observed)
        self.assertIn(str(config), retained.errors)
        self.assertIn(str(path), '; '.join(retained.blocked_hosts['codex'].values()))
        self.assertNotIn('claude', retained.blocked_hosts)

    def test_unreadable_explicit_legacy_roots_identify_the_selected_hook_file(self):
        from installer import transaction
        for inner, detail in (('python3 ledger.py --root', '--root'),
                              ('python3 ledger.py --session-intent-root relative', '--session-intent-root'),
                              ("python3 ledger.py --root '/bad", 'quotation')):
            with self.subTest(inner=inner):
                payload = base64.urlsafe_b64encode(inner.encode()).decode()
                command = (f'python3 {shlex.quote(str(Path(install_hooks.__file__).with_name("hook_profile_gate.py")))} '
                           f'run session-intent codex {payload}')
                path = self._write_settings('codex', {'hooks': {'UserPromptSubmit': [
                    {'hooks': [{'type': 'command', 'command': command}]}]}})
                observed = transaction.installed_ledger_locations()
                self.assertIn('codex', observed.unavailable_hosts)
                cause = observed.unavailable_hosts['codex']
                self.assertIn(str(path), cause)
                self.assertIn(detail, cause)

    def test_conflicting_hooks_are_observed_unless_fallback_is_disabled(self):
        self._write_legacy_roots("codex", self.fake_home / "one", self.fake_home / "two")
        with self.assertRaisesRegex(ValueError, "conflicting ledger roots"):
            install_hooks.observed_installation("codex")
        self.assertEqual(install_hooks.observed_installation("codex", hook_fallback=False), {})

    def test_explicit_default_destination_override_skips_conflicting_hooks(self):
        self._write_legacy_roots("codex", self.fake_home / "one", self.fake_home / "two")
        override = str(self.fake_home / "override")
        with patch.dict(os.environ, {"GHOST_ALICE_SESSION_INTENT_ROOT": override}):
            self.assertEqual(install_hooks._default_destination("codex").ledger_root, override)


class TestInstallerFixtureIsolation(unittest.TestCase):
    def test_temp_home_fixture_isolates_inherited_platform_directories(self):
        with tempfile.TemporaryDirectory() as inherited:
            parent_env = {
                "HOME": inherited,
                "CODEX_HOME": str(Path(inherited) / "codex-live"),
                "CLAUDE_CONFIG_DIR": str(Path(inherited) / "claude-live"),
            }
            with patch.dict(os.environ, parent_env):
                before = {key: os.environ.get(key) for key in parent_env}
                fixture = TempHomeTestCase()
                fixture.setUp()
                try:
                    self.assertEqual(install_hooks._resolve_codex_dir(), fixture.fake_home / ".codex")
                    self.assertEqual(install_hooks._resolve_claude_dir(), fixture.fake_home / ".claude")
                finally:
                    fixture.tearDown()
                    fixture.doCleanups()
                self.assertEqual({key: os.environ.get(key) for key in parent_env}, before)

    def test_session_start_fixture_restores_all_parent_environment_values(self):
        with tempfile.TemporaryDirectory() as inherited:
            parent_env = {
                "HOME": inherited,
                "CODEX_HOME": str(Path(inherited) / "codex-live"),
                "CLAUDE_CONFIG_DIR": str(Path(inherited) / "claude-live"),
            }
            with patch.dict(os.environ, parent_env):
                before = {key: os.environ.get(key) for key in parent_env}
                fixture = TestSessionStartHook()
                fixture.setUp()
                try:
                    self.assertEqual(install_hooks._resolve_codex_dir(), Path(fixture.tmp.name))
                    self.assertEqual(install_hooks._resolve_claude_dir(), Path(fixture.tmp.name))
                finally:
                    fixture.tearDown()
                    fixture.doCleanups()
                self.assertEqual({key: os.environ.get(key) for key in parent_env}, before)


class TestInstallHook(TempHomeTestCase):
    def test_reinstall_replaces_an_old_intake_registration_with_the_current_command(self):
        # 0.5.0 wrote the instruction text into the registration; it is an old form, not a caller policy.
        from install_destination import InstallDestination, use
        for platform in ('codex', 'claude'):
            with self.subTest(platform=platform):
                destination = InstallDestination(mode='isolated', owned_root=str(self.fake_home),
                    platform_dir=str(self.fake_home / platform), skills_dir=str(self.fake_home / 'skills'),
                    ghost_root=str(self.fake_home / 'ghost'), ledger_root=str(self.fake_home / 'ledger'),
                    project_root=str(self.fake_home / 'project'),
                    core_source_root=str(Path(install_hooks.__file__).resolve().parents[1]))
                path = Path(destination.platform_dir) / ('hooks.json' if platform == 'codex' else 'settings.json')

                def intake_commands():
                    return [h['command'] for r in json.loads(path.read_text())['hooks']['UserPromptSubmit']
                            for h in r['hooks'] if '[hook-runner:session-intent]' in h['command']]

                with use(destination):
                    install_hooks.install_hook(platform, destination=destination)
                    current = intake_commands()
                    command = install_hooks._session_intent_analyzer_command(platform=platform, output_format='json', payload_mode=True)
                    entry = install_hooks._hook_runner_command_entry('session-intent',
                        command + ' --internal-b64 ' + base64.urlsafe_b64encode(b'Old instruction').decode(),
                        install_hooks.SESSION_INTENT_MARKER, platform_key=platform)
                    settings = json.loads(path.read_text())
                    for row in settings['hooks']['UserPromptSubmit']:
                        row['hooks'] = [h for h in row['hooks'] if '[hook-runner:session-intent]' not in h['command']]
                    settings['hooks']['UserPromptSubmit'].append(entry)
                    path.write_text(json.dumps(settings))
                    install_hooks.install_hook(platform, destination=destination)
                self.assertEqual(intake_commands(), current)

    def test_legacy_managed_removal_preserves_custom_sibling(self):
        marker = install_hooks.LEGACY_SESSION_INTENT_MARKERS[0]
        rows = [{'matcher': 'keep-matcher', 'custom': 'keep-metadata', 'hooks': [
            {'type': 'command', 'command': 'echo retired # ' + marker},
            {'type': 'command', 'command': 'echo custom-sibling'}]}]
        self.assertEqual(install_hooks._remove_hook_commands_by_command(rows, lambda command: marker in command), 1)
        self.assertEqual(rows, [{'matcher': 'keep-matcher', 'custom': 'keep-metadata', 'hooks': [
            {'type': 'command', 'command': 'echo custom-sibling'}]}])

    def test_managed_intake_reinstall_preserves_custom_sibling_commands_and_settings(self):
        from install_destination import InstallDestination
        for platform in ('codex', 'claude'):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as temporary:
                owned = Path(temporary)
                destination = InstallDestination(mode='isolated', owned_root=str(owned),
                    platform_dir=str(owned / platform), skills_dir=str(owned / 'skills'),
                    ghost_root=str(owned / 'ghost'), ledger_root=str(owned / 'exact-ledger'),
                    project_root=str(owned / 'exact-project'),
                    core_source_root=str(Path(install_hooks.__file__).resolve().parents[1]))
                # Existing installed managed commands contain the prior generated text.
                with patch.dict(os.environ, {install_hooks.HOOK_SHARED_DIR_ENV: '',
                                             'GHOST_ALICE_RUNTIME_SHARED_DIR': ''}), \
                     patch.object(install_hooks, 'SESSION_INTENT_INTERNAL', 'previous generated intake'):
                    self.assertEqual(install_hooks.install_hook(platform, destination=destination).legacy_status, 'installed')
                config = owned / platform / ('hooks.json' if platform == 'codex' else 'settings.json')
                before = json.loads(config.read_text())
                before['customSetting'] = {'preserve': ['value']}
                for row in before['hooks']['UserPromptSubmit']:
                    command = install_hooks._entry_command(row)
                    if install_hooks.SESSION_INTENT_MARKER in command:
                        row['customEntryMetadata'] = 'preserve'
                        row['hooks'].append({'type': 'command', 'command': 'echo custom-sibling'})
                config.write_text(json.dumps(before))
                with patch.dict(os.environ, {install_hooks.HOOK_SHARED_DIR_ENV: '',
                                             'GHOST_ALICE_RUNTIME_SHARED_DIR': ''}):
                    self.assertEqual(install_hooks.install_hook(platform, destination=destination).legacy_status, 'already')
                after = json.loads(config.read_text())
                self.assertEqual(after['customSetting'], before['customSetting'])
                custom = [row for row in after['hooks']['UserPromptSubmit']
                          if row.get('customEntryMetadata') == 'preserve']
                self.assertEqual(len(custom), 1)
                self.assertEqual(custom, [row for row in before['hooks']['UserPromptSubmit']
                                          if row.get('customEntryMetadata') == 'preserve'])
                for event in set(before['hooks']) - {'UserPromptSubmit'}:
                    self.assertEqual(after['hooks'][event], before['hooks'][event])
                commands = [hook['command'] for row in after['hooks']['UserPromptSubmit'] for hook in row['hooks']]
                self.assertEqual(sum(install_hooks.SESSION_INTENT_MARKER in command for command in commands), 1)
                self.assertFalse(any(install_hooks.HOOK_MARKER in command for command in commands))
                for command in commands:
                    decoded = _visible_and_runner_payload_text(command)
                    if 'session_intent_analyzer_hook.py' in decoded:
                        self.assertIn(str(owned / 'exact-ledger'), decoded)

    """Install behavior tests."""

    def _fake_node(self, directory: str) -> Path:
        node = self.fake_home / directory / ("node.exe" if os.name == "nt" else "node")
        node.parent.mkdir(parents=True, exist_ok=True)
        node.write_text("# fake node\n", encoding="utf-8")
        _make_node_executable(node)
        return node

    def _resolve_isolated_node_source(self, source: str, node: Path) -> str | None:
        codex_config = self._codex_config_toml()
        codex_config.unlink(missing_ok=True)
        runtime_config_file = install_hooks.runtime_config.config_path(self.fake_home)
        runtime_config_file.unlink(missing_ok=True)
        env = {
            "CODEX_HOME": str(codex_config.parent),
            "GHOST_ALICE_NODE": "",
            "NODE_REPL_NODE_PATH": "",
        }
        platform = "claude"
        if source == "env":
            env["GHOST_ALICE_NODE"] = str(node)
        elif source == "codex-config":
            platform = "codex"
            codex_config.parent.mkdir(parents=True, exist_ok=True)
            codex_config.write_text(
                "[mcp_servers.node_repl.env]\n"
                f"NODE_REPL_NODE_PATH = {json.dumps(node.as_posix())}\n",
                encoding="utf-8",
            )
        elif source == "registration":
            install_hooks.runtime_config.save_config(
                {"hook_runtime": {"node": {platform: str(node.resolve())}}},
                home=self.fake_home,
            )
        else:
            self.fail(f"unknown Node source fixture: {source}")

        with (
            patch.dict(os.environ, env, clear=False),
            patch.object(install_hooks.shutil, "which", return_value=None),
        ):
            return install_hooks._resolve_node_runtime(platform)

    def test_node_runtime_normalization_uses_shared_usability_predicate(self):
        node = self._fake_node("shared-usability")

        with patch.object(
            install_hooks.runtime_config,
            "is_usable_node_runtime",
            return_value=False,
            create=True,
        ) as usability:
            normalized = install_hooks._normalized_node_runtime(node)

        self.assertIsNone(normalized)
        usability.assert_called_once_with(node.resolve())

    @unittest.skipUnless(os.name != "nt", "POSIX execute bits are not enforced on Windows")
    def test_posix_non_executable_explicit_node_sources_are_rejected(self):
        for source in ("env", "codex-config", "registration"):
            with self.subTest(source=source):
                node = self._fake_node(f"non-executable-{source}")
                node.chmod(0o600)

                self.assertIsNone(self._resolve_isolated_node_source(source, node))

    @unittest.skipUnless(os.name != "nt", "POSIX execute bits are not enforced on Windows")
    def test_posix_executable_explicit_node_sources_are_accepted(self):
        for source in ("env", "codex-config", "registration"):
            with self.subTest(source=source):
                node = self._fake_node(f"executable-{source}")
                node.chmod(0o700)

                resolved = self._resolve_isolated_node_source(source, node)

                self.assertEqual(Path(resolved).resolve(), node.resolve())

    def test_node_runtime_normalization_resolves_before_validating_identity(self):
        real_node = self._fake_node("real-runtime")
        runtime_alias = self.fake_home / "runtime-alias"
        runtime_alias.write_text("simulated link entry\n", encoding="utf-8")
        resolved_node = real_node.resolve()
        original_resolve = Path.resolve

        def simulated_resolve(candidate: Path, *args, **kwargs) -> Path:
            if candidate == runtime_alias:
                return resolved_node
            return original_resolve(candidate, *args, **kwargs)

        with patch.object(Path, "resolve", new=simulated_resolve):
            normalized = install_hooks._normalized_node_runtime(runtime_alias)
            renormalized = install_hooks._normalized_node_runtime(normalized)

        self.assertEqual(normalized, str(resolved_node))
        self.assertEqual(renormalized, normalized)

    def test_node_named_alias_to_different_runtime_is_rejected(self):
        other_runtime = self.fake_home / "other-runtime" / (
            "python.exe" if os.name == "nt" else "python"
        )
        other_runtime.parent.mkdir(parents=True, exist_ok=True)
        other_runtime.write_text("# not node\n", encoding="utf-8")
        node_alias = self.fake_home / "alias" / (
            "node.exe" if os.name == "nt" else "node"
        )
        node_alias.parent.mkdir(parents=True, exist_ok=True)
        node_alias.write_text("simulated link entry\n", encoding="utf-8")
        resolved_other_runtime = other_runtime.resolve()
        original_resolve = Path.resolve

        def simulated_resolve(candidate: Path, *args, **kwargs) -> Path:
            if candidate == node_alias:
                return resolved_other_runtime
            return original_resolve(candidate, *args, **kwargs)

        with patch.object(Path, "resolve", new=simulated_resolve):
            self.assertIsNone(install_hooks._normalized_node_runtime(node_alias))

    def test_codex_config_wrong_nested_shapes_fall_back_to_registered_runtime(self):
        registered_node = self._fake_node("registered")
        path_node = self._fake_node("path")
        install_hooks.runtime_config.save_config(
            {"hook_runtime": {"node": {"codex": str(registered_node)}}},
            home=self.fake_home,
        )
        config_toml = self._codex_config_toml()
        config_toml.parent.mkdir(parents=True, exist_ok=True)
        wrong_shapes = {
            "mcp_servers": 'mcp_servers = "not-a-table"\n',
            "node_repl": '[mcp_servers]\nnode_repl = "not-a-table"\n',
            "env": '[mcp_servers.node_repl]\nenv = "not-a-table"\n',
        }
        node_env = {
            "CODEX_HOME": str(config_toml.parent),
            "GHOST_ALICE_NODE": "",
            "NODE_REPL_NODE_PATH": "",
        }

        with (
            patch.dict(os.environ, node_env, clear=False),
            patch.object(install_hooks.shutil, "which", return_value=str(path_node)),
        ):
            for level, config_text in wrong_shapes.items():
                with self.subTest(level=level):
                    config_toml.write_text(config_text, encoding="utf-8")
                    self.assertIsNone(
                        install_hooks._configured_node_runtime_from_codex_config()
                    )
                    self.assertEqual(
                        Path(install_hooks._resolve_node_runtime("codex")).resolve(),
                        registered_node.resolve(),
                    )

    def test_codex_config_invalid_utf8_falls_back_to_path(self):
        path_node = self._fake_node("path")
        config_toml = self._codex_config_toml()
        config_toml.parent.mkdir(parents=True, exist_ok=True)
        config_toml.write_bytes(b"\xff")
        node_env = {
            "CODEX_HOME": str(config_toml.parent),
            "GHOST_ALICE_NODE": "",
            "NODE_REPL_NODE_PATH": "",
        }

        with (
            patch.dict(os.environ, node_env, clear=False),
            patch.object(install_hooks.shutil, "which", return_value=str(path_node)),
        ):
            self.assertIsNone(
                install_hooks._configured_node_runtime_from_codex_config()
            )
            resolved = install_hooks._resolve_node_runtime("codex")

        self.assertEqual(Path(resolved).resolve(), path_node.resolve())

    def test_explicit_node_environment_remains_independent_of_malformed_codex_config(self):
        explicit_node = self._fake_node("explicit")
        path_node = self._fake_node("path")
        config_toml = self._codex_config_toml()
        config_toml.parent.mkdir(parents=True, exist_ok=True)
        config_toml.write_bytes(b"\xff")
        node_env = {
            "CODEX_HOME": str(config_toml.parent),
            "GHOST_ALICE_NODE": str(explicit_node),
            "NODE_REPL_NODE_PATH": "",
        }

        with (
            patch.dict(os.environ, node_env, clear=False),
            patch.object(install_hooks.shutil, "which", return_value=str(path_node)),
        ):
            resolved = install_hooks._resolve_node_runtime("codex")

        self.assertEqual(Path(resolved).resolve(), explicit_node.resolve())

    def test_node_runtime_command_uses_sentinel_without_runtime_lookup(self):
        selected_node = self._fake_node("selected")

        with patch.object(
            install_hooks,
            "_resolve_node_runtime",
            return_value=str(selected_node),
        ) as resolver:
            omitted = install_hooks._node_runtime_command("claude")
            explicit_none = install_hooks._node_runtime_command("claude", None)

        self.assertEqual(
            omitted,
            install_hooks._quote_command_arg(install_hooks.runtime_config.HOOK_NODE_SENTINEL),
        )
        self.assertEqual(
            explicit_none,
            install_hooks._quote_command_arg(install_hooks.runtime_config.HOOK_NODE_SENTINEL),
        )
        resolver.assert_not_called()

        with self.assertRaisesRegex(RuntimeError, "Invalid Node.js runtime"):
            install_hooks._node_runtime_command(
                "claude",
                selected_node.with_name("missing-node"),
            )

    def test_cli_resolves_node_once_and_persists_the_command_runtime(self):
        self._create_platform_dir("claude")
        selected_node = self._fake_node("selected")
        changed_path_node = self._fake_node("changed-path")
        output = io.StringIO()

        with (
            patch.object(sys, "argv", ["install_hooks.py", "--platform", "claude"]),
            patch.object(
                install_hooks,
                "_resolve_node_runtime",
                side_effect=[
                    str(selected_node),
                    str(changed_path_node),
                    str(changed_path_node),
                ],
            ) as resolver,
            patch.object(install_hooks, "_path_node_runtime_available", return_value=False),
            contextlib.redirect_stdout(output),
        ):
            result = install_hooks.main()

        settings = self._read_settings("claude")
        command = _visible_and_runner_payload_text(
            settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        ).replace("\\", "/")
        config_path = self.fake_home / ".ghost-alice" / "config.json"

        self.assertEqual(result, 0, msg=output.getvalue())
        self.assertEqual(resolver.call_count, 1)
        self.assertIn(install_hooks.runtime_config.HOOK_NODE_SENTINEL, command)
        self.assertNotIn(selected_node.as_posix(), command)
        self.assertNotIn(changed_path_node.as_posix(), command)
        self.assertTrue(config_path.exists())
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(
            Path(config["hook_runtime"]["node"]["claude"]).resolve(),
            selected_node.resolve(),
        )
        self.assertIn(f"Current hook install can use configured Node runtime: {selected_node}", output.getvalue())

    def test_cli_status_resolves_missing_node_once_and_reuses_snapshot(self):
        self._write_settings("claude", {})
        output = io.StringIO()

        with (
            patch.object(
                sys,
                "argv",
                ["install_hooks.py", "--platform", "claude", "--status"],
            ),
            patch.object(
                install_hooks,
                "_resolve_node_runtime",
                return_value=None,
            ) as resolver,
            patch.object(install_hooks, "_path_node_runtime_available", return_value=False),
            contextlib.redirect_stdout(output),
        ):
            result = install_hooks.main()

        self.assertEqual(result, 0, msg=output.getvalue())
        resolver.assert_called_once_with("claude")
        self.assertIn("Node.js guidance:", output.getvalue())

    def test_install_registers_runtime_when_current_settings_need_no_write(self):
        self._create_platform_dir("claude")
        selected_node = self._fake_node("selected")
        config_path = self.fake_home / ".ghost-alice" / "config.json"
        node_env = {
            "GHOST_ALICE_NODE": str(selected_node),
            "NODE_REPL_NODE_PATH": "",
        }

        with patch.dict(os.environ, node_env, clear=False):
            self.assertEqual(install_hooks.install_hook("claude").legacy_status, "installed")
            config_path.unlink(missing_ok=True)
            result = install_hooks.install_hook("claude")

        self.assertEqual(result.legacy_status, "already")
        self.assertTrue(config_path.exists())
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(
            Path(config["hook_runtime"]["node"]["claude"]).resolve(),
            selected_node.resolve(),
        )

    def test_failed_settings_write_does_not_register_runtime(self):
        self._create_platform_dir("claude")
        selected_node = self._fake_node("selected")
        node_env = {
            "GHOST_ALICE_NODE": str(selected_node),
            "NODE_REPL_NODE_PATH": "",
        }

        with (
            patch.dict(os.environ, node_env, clear=False),
            patch.object(install_hooks, "_write_settings", side_effect=OSError("write failed")),
            patch.object(install_hooks.runtime_config, "save_config") as save_config,
            self.assertRaisesRegex(OSError, "write failed"),
        ):
            install_hooks.install_hook("claude")

        save_config.assert_not_called()
        self.assertFalse((self.fake_home / ".ghost-alice" / "config.json").exists())

    def test_successful_settings_write_reports_exact_saved_path(self):
        settings_file = self._config_file("claude")
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            install_hooks._write_settings(settings_file, {"updated": True})

        self.assertEqual(
            output.getvalue(),
            f"  [install_hooks] Saved: {settings_file}\n",
        )

    def test_settings_write_preserves_existing_symlink_and_target_permissions(self):
        settings_file = self._config_file("claude")
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        target = self.fake_home / "settings-target" / "settings.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('{"keep": true}\n', encoding="utf-8")
        original_mode = stat.S_IMODE(target.stat().st_mode)
        self._symlink_file_or_skip(settings_file, target)
        original_link = os.readlink(settings_file)

        install_hooks._write_settings(settings_file, {"updated": True})

        self.assertTrue(settings_file.is_symlink())
        self.assertEqual(os.readlink(settings_file), original_link)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"updated": True})
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), original_mode)

    def test_settings_write_uses_runtime_atomic_resolved_destination(self):
        settings_file = self._config_file("claude")
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        link_entry_bytes = b'{"simulated_link_entry": true}\n'
        settings_file.write_bytes(link_entry_bytes)
        target = self.fake_home / "settings-target" / "settings.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b'{"old_target": true}\n')
        original_mode = stat.S_IMODE(target.stat().st_mode)
        original_is_symlink = Path.is_symlink
        original_resolve = Path.resolve

        def simulated_is_symlink(candidate: Path) -> bool:
            if candidate == settings_file:
                return True
            return original_is_symlink(candidate)

        def simulated_resolve(candidate: Path, *args, **kwargs) -> Path:
            if candidate == settings_file:
                return target
            return original_resolve(candidate, *args, **kwargs)

        with (
            patch.object(Path, "is_symlink", new=simulated_is_symlink),
            patch.object(Path, "resolve", new=simulated_resolve),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            install_hooks._write_settings(settings_file, {"updated": True})

        self.assertEqual(settings_file.read_bytes(), link_entry_bytes)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"updated": True})
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), original_mode)

    def test_partial_settings_write_failure_preserves_existing_bytes_and_cleans_temp(self):
        settings_file = self._write_settings("claude", {"keep": "exact"})
        original_settings = b'{  "keep": "exact"  }\n'
        settings_file.write_bytes(original_settings)
        write_error = OSError("partial settings write failed")
        original_open = builtins.open
        original_fdopen = os.fdopen

        def failing_open(file, mode="r", *args, **kwargs):
            handle = original_open(file, mode, *args, **kwargs)
            if "w" in mode and Path(file) == settings_file:
                return _FailAfterPartialWrite(handle, write_error)
            return handle

        def failing_fdopen(fd, *args, **kwargs):
            return _FailAfterPartialWrite(
                original_fdopen(fd, *args, **kwargs),
                write_error,
            )

        with (
            patch.object(builtins, "open", side_effect=failing_open),
            patch.object(
                install_hooks.runtime_config.os,
                "fdopen",
                side_effect=failing_fdopen,
            ),
            self.assertRaises(OSError) as raised,
        ):
            install_hooks._write_settings(settings_file, {"changed": True})

        self.assertIs(raised.exception, write_error)
        self.assertEqual(settings_file.read_bytes(), original_settings)
        self.assertEqual(
            list(settings_file.parent.glob(f".{settings_file.name}.*.tmp")),
            [],
        )

    def test_symlink_settings_write_failure_preserves_link_and_target(self):
        settings_file = self._config_file("claude")
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        target = self.fake_home / "settings-target" / "settings.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        original_settings = b'{  "keep": "exact"  }\n'
        target.write_bytes(original_settings)
        self._symlink_file_or_skip(settings_file, target)
        original_link = os.readlink(settings_file)
        write_error = OSError("partial symlink settings write failed")
        original_fdopen = os.fdopen

        def failing_fdopen(fd, *args, **kwargs):
            return _FailAfterPartialWrite(
                original_fdopen(fd, *args, **kwargs),
                write_error,
            )

        with (
            patch.object(
                install_hooks.runtime_config.os,
                "fdopen",
                side_effect=failing_fdopen,
            ),
            patch.object(
                tempfile,
                "mkstemp",
                wraps=tempfile.mkstemp,
            ) as mkstemp,
            self.assertRaises(OSError) as raised,
        ):
            install_hooks._write_settings(settings_file, {"changed": True})

        self.assertIs(raised.exception, write_error)
        self.assertTrue(settings_file.is_symlink())
        self.assertEqual(os.readlink(settings_file), original_link)
        self.assertEqual(target.read_bytes(), original_settings)
        # macOS exposes the same temporary directory through /var and /private/var.
        self.assertEqual(Path(mkstemp.call_args.kwargs["dir"]).resolve(), target.parent.resolve())
        self.assertEqual(list(target.parent.glob(f".{target.name}.*.tmp")), [])

    def test_resolved_settings_target_failure_preserves_entry_and_target_bytes(self):
        settings_file = self._config_file("claude")
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        link_entry_bytes = b'{"simulated_link_entry": true}\n'
        settings_file.write_bytes(link_entry_bytes)
        target = self.fake_home / "settings-target" / "settings.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target_bytes = b'{"old_target": true}\n'
        target.write_bytes(target_bytes)
        original_is_symlink = Path.is_symlink
        original_resolve = Path.resolve
        original_fdopen = os.fdopen
        write_error = OSError("resolved settings temp write failed")

        def simulated_is_symlink(candidate: Path) -> bool:
            if candidate == settings_file:
                return True
            return original_is_symlink(candidate)

        def simulated_resolve(candidate: Path, *args, **kwargs) -> Path:
            if candidate == settings_file:
                return target
            return original_resolve(candidate, *args, **kwargs)

        def failing_fdopen(fd, *args, **kwargs):
            return _FailAfterPartialWrite(
                original_fdopen(fd, *args, **kwargs),
                write_error,
            )

        with (
            patch.object(Path, "is_symlink", new=simulated_is_symlink),
            patch.object(Path, "resolve", new=simulated_resolve),
            patch.object(
                install_hooks.runtime_config.os,
                "fdopen",
                side_effect=failing_fdopen,
            ),
            self.assertRaises(OSError) as raised,
        ):
            install_hooks._write_settings(settings_file, {"changed": True})

        self.assertIs(raised.exception, write_error)
        self.assertEqual(settings_file.read_bytes(), link_entry_bytes)
        self.assertEqual(target.read_bytes(), target_bytes)

    def test_status_uses_registered_runtime_after_path_changes(self):
        self._create_platform_dir("claude")
        installed_node = self._fake_node("installed")
        changed_path_node = self._fake_node("changed-path")
        node_env = {
            "GHOST_ALICE_NODE": str(installed_node),
            "NODE_REPL_NODE_PATH": "",
        }
        with patch.dict(os.environ, node_env, clear=False):
            self.assertEqual(install_hooks.install_hook("claude").legacy_status, "installed")

        original_which = shutil.which

        def changed_which(command: str, *args, **kwargs) -> str | None:
            if command in {"node", "node.exe"}:
                return str(changed_path_node)
            return original_which(command, *args, **kwargs)

        with (
            patch.dict(
                os.environ,
                {"GHOST_ALICE_NODE": "", "NODE_REPL_NODE_PATH": ""},
                clear=False,
            ),
            patch.object(install_hooks.shutil, "which", side_effect=changed_which),
        ):
            status = install_hooks.check_status("claude")

        self.assertEqual(status, "installed")

    def test_status_resolves_missing_node_runtime_exactly_once(self):
        self._create_platform_dir("claude")
        selected_node = self._fake_node("installed")
        with (
            patch.dict(
                os.environ,
                {
                    "GHOST_ALICE_NODE": str(selected_node),
                    "NODE_REPL_NODE_PATH": "",
                },
                clear=False,
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(install_hooks.install_hook("claude").legacy_status, "installed")

        with patch.object(
            install_hooks,
            "_resolve_node_runtime",
            return_value=None,
        ) as resolver:
            install_hooks.check_status_detail("claude")

        resolver.assert_called_once_with("claude")

    def test_claude_node_runtime_precedence_keeps_overrides_then_registration(self):
        ghost_node = self._fake_node("ghost-override")
        repl_node = self._fake_node("repl-override")
        registered_node = self._fake_node("registered")
        path_node = self._fake_node("path")
        install_hooks.runtime_config.save_config(
            {"hook_runtime": {"node": {"claude": str(registered_node)}}},
            home=self.fake_home,
        )

        cases = (
            (str(ghost_node), str(repl_node), ghost_node),
            ("", str(repl_node), repl_node),
            ("", "", registered_node),
        )
        with patch.object(install_hooks.shutil, "which", return_value=str(path_node)):
            for ghost_value, repl_value, expected in cases:
                with self.subTest(expected=expected):
                    with patch.dict(
                        os.environ,
                        {
                            "GHOST_ALICE_NODE": ghost_value,
                            "NODE_REPL_NODE_PATH": repl_value,
                        },
                        clear=False,
                    ):
                        resolved = install_hooks._resolve_node_runtime("claude")
                    self.assertEqual(Path(resolved).resolve(), expected.resolve())

    def test_runtime_persistence_failure_restores_existing_settings(self):
        settings_file = self._write_settings("claude", {"keep": "exact"})
        settings_file.write_bytes(b'{  "keep": "exact" }\n')
        original_settings = settings_file.read_bytes()
        config_file = install_hooks.runtime_config.config_path(self.fake_home)
        config_file.parent.mkdir(parents=True, exist_ok=True)
        original_config = b'{  "agent_visibility": {"profile": "minimal"}  }\n'
        config_file.write_bytes(original_config)
        selected_node = self._fake_node("selected")
        persistence_error = OSError("runtime persistence failed")
        events: list[str] = []
        output = io.StringIO()
        original_write_settings = install_hooks._write_settings

        def recording_write_settings(*args, **kwargs):
            events.append("settings")
            return original_write_settings(*args, **kwargs)

        def failing_save_config(*args, **kwargs):
            events.append("runtime")
            config_file.write_bytes(b'{"hook_runtime":')
            raise persistence_error

        with (
            patch.dict(
                os.environ,
                {
                    "GHOST_ALICE_NODE": str(selected_node),
                    "NODE_REPL_NODE_PATH": "",
                },
                clear=False,
            ),
            patch.object(install_hooks, "_write_settings", side_effect=recording_write_settings),
            patch.object(install_hooks.runtime_config, "save_config", side_effect=failing_save_config),
            contextlib.redirect_stdout(output),
            self.assertRaises(OSError) as raised,
        ):
            install_hooks.install_hook("claude")

        self.assertIs(raised.exception, persistence_error)
        self.assertEqual(events, ["settings", "runtime"])
        self.assertEqual(settings_file.read_bytes(), original_settings)
        self.assertEqual(config_file.read_bytes(), original_config)
        self.assertNotIn("Saved:", output.getvalue())

    def test_broken_symlink_snapshot_is_restored_when_target_parent_is_already_absent(self):
        settings_file = self._config_file("claude")
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        lexical_entry = b"simulated broken symlink entry"
        settings_file.write_bytes(lexical_entry)
        settings_target = self.fake_home / "missing-target-parent" / "settings.json"
        original_is_symlink = Path.is_symlink
        original_resolve = Path.resolve

        def simulated_is_symlink(candidate: Path) -> bool:
            if candidate == settings_file:
                return True
            return original_is_symlink(candidate)

        def simulated_resolve(candidate: Path, *args, **kwargs) -> Path:
            if candidate == settings_file:
                return settings_target
            return original_resolve(candidate, *args, **kwargs)

        with (
            patch.object(Path, "is_symlink", new=simulated_is_symlink),
            patch.object(Path, "resolve", new=simulated_resolve),
        ):
            install_hooks._restore_settings_snapshot(settings_file, False, None)

        self.assertEqual(settings_file.read_bytes(), lexical_entry)
        self.assertFalse(settings_target.exists())
        self.assertFalse(settings_target.parent.exists())

    def test_broken_symlink_snapshot_removes_target_created_during_write(self):
        settings_file = self._config_file("claude")
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        lexical_entry = b"simulated broken symlink entry"
        settings_file.write_bytes(lexical_entry)
        settings_target = self.fake_home / "created-target" / "settings.json"
        settings_target.parent.mkdir(parents=True, exist_ok=True)
        settings_target.write_bytes(b"created during settings write")
        original_is_symlink = Path.is_symlink
        original_resolve = Path.resolve

        def simulated_is_symlink(candidate: Path) -> bool:
            if candidate == settings_file:
                return True
            return original_is_symlink(candidate)

        def simulated_resolve(candidate: Path, *args, **kwargs) -> Path:
            if candidate == settings_file:
                return settings_target
            return original_resolve(candidate, *args, **kwargs)

        with (
            patch.object(Path, "is_symlink", new=simulated_is_symlink),
            patch.object(Path, "resolve", new=simulated_resolve),
        ):
            install_hooks._restore_settings_snapshot(settings_file, False, None)

        self.assertEqual(settings_file.read_bytes(), lexical_entry)
        self.assertFalse(settings_target.exists())
        self.assertTrue(settings_target.parent.is_dir())

    def test_persistence_failure_after_broken_symlink_target_disappears_reraises_original(self):
        self._create_platform_dir("claude")
        settings_file = self._config_file("claude")
        lexical_entry = b"simulated broken symlink entry"
        settings_file.write_bytes(lexical_entry)
        settings_target = self.fake_home / "transient-target" / "settings.json"
        settings_target.parent.mkdir(parents=True, exist_ok=True)
        selected_node = self._fake_node("selected")
        persistence_error = OSError("runtime persistence failed")
        output = io.StringIO()
        original_exists = Path.exists
        original_is_symlink = Path.is_symlink
        original_resolve = Path.resolve

        def simulated_exists(candidate: Path) -> bool:
            if candidate == settings_file:
                return False
            return original_exists(candidate)

        def simulated_is_symlink(candidate: Path) -> bool:
            if candidate == settings_file:
                return True
            return original_is_symlink(candidate)

        def simulated_resolve(candidate: Path, *args, **kwargs) -> Path:
            if candidate == settings_file:
                return settings_target
            return original_resolve(candidate, *args, **kwargs)

        def failing_save_config(*args, **kwargs):
            self.assertTrue(settings_target.is_file())
            settings_target.unlink()
            settings_target.parent.rmdir()
            raise persistence_error

        with (
            patch.dict(
                os.environ,
                {
                    "GHOST_ALICE_NODE": str(selected_node),
                    "NODE_REPL_NODE_PATH": "",
                },
                clear=False,
            ),
            patch.object(Path, "exists", new=simulated_exists),
            patch.object(Path, "is_symlink", new=simulated_is_symlink),
            patch.object(Path, "resolve", new=simulated_resolve),
            patch.object(
                install_hooks.runtime_config,
                "save_config",
                side_effect=failing_save_config,
            ),
            contextlib.redirect_stdout(output),
            self.assertRaises(BaseException) as raised,
        ):
            install_hooks.install_hook("claude")

        self.assertIs(raised.exception, persistence_error)
        self.assertEqual(settings_file.read_bytes(), lexical_entry)
        self.assertFalse(settings_target.exists())
        self.assertFalse(settings_target.parent.exists())
        self.assertNotIn(f"Saved: {settings_file}", output.getvalue())

    def test_runtime_persistence_failure_restores_symlink_targets_and_topology(self):
        self._create_platform_dir("claude")
        settings_file = self._config_file("claude")
        settings_target = self.fake_home / "settings-target" / "settings.json"
        settings_target.parent.mkdir(parents=True, exist_ok=True)
        original_settings = b'{  "keep": "exact"  }\n'
        settings_target.write_bytes(original_settings)
        self._symlink_file_or_skip(settings_file, settings_target)
        original_settings_link = os.readlink(settings_file)

        config_file = install_hooks.runtime_config.config_path(self.fake_home)
        config_file.parent.mkdir(parents=True, exist_ok=True)
        config_target = self.fake_home / "runtime-target" / "config.json"
        config_target.parent.mkdir(parents=True, exist_ok=True)
        original_config = b'{  "agent_visibility": {"profile": "minimal"}  }\n'
        config_target.write_bytes(original_config)
        self._symlink_file_or_skip(config_file, config_target)
        original_config_link = os.readlink(config_file)

        selected_node = self._fake_node("selected")
        persistence_error = OSError("runtime persistence failed")

        def failing_save_config(*args, **kwargs):
            config_file.write_bytes(b'{"hook_runtime":')
            raise persistence_error

        with (
            patch.dict(
                os.environ,
                {
                    "GHOST_ALICE_NODE": str(selected_node),
                    "NODE_REPL_NODE_PATH": "",
                },
                clear=False,
            ),
            patch.object(
                install_hooks.runtime_config,
                "save_config",
                side_effect=failing_save_config,
            ),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(OSError) as raised,
        ):
            install_hooks.install_hook("claude")

        self.assertIs(raised.exception, persistence_error)
        self.assertTrue(settings_file.is_symlink())
        self.assertEqual(os.readlink(settings_file), original_settings_link)
        self.assertEqual(settings_target.read_bytes(), original_settings)
        self.assertTrue(config_file.is_symlink())
        self.assertEqual(os.readlink(config_file), original_config_link)
        self.assertEqual(config_target.read_bytes(), original_config)

    def test_saved_log_failure_is_nonfatal_after_both_files_commit(self):
        self._create_platform_dir("claude")
        settings_file = self._config_file("claude")
        selected_node = self._fake_node("selected")
        saved_log_error = OSError("saved log failed")
        original_log = install_hooks._log

        def failing_saved_log(message: str) -> None:
            if message == f"Saved: {settings_file}":
                raise saved_log_error
            original_log(message)

        with (
            patch.dict(
                os.environ,
                {
                    "GHOST_ALICE_NODE": str(selected_node),
                    "NODE_REPL_NODE_PATH": "",
                },
                clear=False,
            ),
            patch.object(install_hooks, "_log", side_effect=failing_saved_log),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = install_hooks.install_hook("claude")

        self.assertEqual(result.legacy_status, "installed")
        self.assertIn("hooks", self._read_settings("claude"))
        config = install_hooks.runtime_config.load_config(env={}, home=self.fake_home)
        self.assertEqual(
            config["hook_runtime"]["node"]["claude"],
            str(selected_node.resolve()),
        )

    def test_runtime_persistence_failure_removes_new_settings_file(self):
        self._create_platform_dir("claude")
        settings_file = self._config_file("claude")
        config_file = install_hooks.runtime_config.config_path(self.fake_home)
        selected_node = self._fake_node("selected")
        persistence_error = OSError("runtime persistence failed")

        def failing_save_config(*args, **kwargs):
            config_file.parent.mkdir(parents=True, exist_ok=True)
            config_file.write_bytes(b'{"hook_runtime":')
            raise persistence_error

        with (
            patch.dict(
                os.environ,
                {
                    "GHOST_ALICE_NODE": str(selected_node),
                    "NODE_REPL_NODE_PATH": "",
                },
                clear=False,
            ),
            patch.object(
                install_hooks.runtime_config,
                "save_config",
                side_effect=failing_save_config,
            ),
            self.assertRaises(OSError) as raised,
        ):
            install_hooks.install_hook("claude")

        self.assertIs(raised.exception, persistence_error)
        self.assertFalse(settings_file.exists())
        self.assertFalse(config_file.exists())

    def test_runtime_persistence_and_settings_rollback_failures_are_both_exposed(self):
        settings_file = self._write_settings("claude", {"keep": "exact"})
        selected_node = self._fake_node("selected")
        persistence_error = OSError("runtime persistence failed")
        rollback_error = OSError("settings rollback failed")
        original_write_bytes = atomic_write.write_bytes
        settings_write_count = 0

        def failing_settings_rollback(path, contents, **options):
            nonlocal settings_write_count
            if Path(path) == settings_file:
                settings_write_count += 1
                if settings_write_count == 2:
                    raise rollback_error
            return original_write_bytes(path, contents, **options)

        with (
            patch.dict(
                os.environ,
                {
                    "GHOST_ALICE_NODE": str(selected_node),
                    "NODE_REPL_NODE_PATH": "",
                },
                clear=False,
            ),
            patch.object(
                install_hooks.runtime_config,
                "save_config",
                side_effect=persistence_error,
            ),
            patch.object(
                atomic_write,
                "write_bytes",
                side_effect=failing_settings_rollback,
            ),
            self.assertRaises(ExceptionGroup) as raised,
        ):
            install_hooks.install_hook("claude")

        self.assertTrue(settings_file.exists())
        self.assertEqual(len(raised.exception.exceptions), 2)
        self.assertIs(raised.exception.exceptions[0], persistence_error)
        self.assertIs(raised.exception.exceptions[1], rollback_error)

    def test_install_into_empty_settings(self):
        """Install hooks into an empty settings file."""
        self._write_settings("claude", {})
        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "installed")

        settings = self._read_settings("claude")
        hooks = settings["hooks"]["UserPromptSubmit"]
        # Intake is the only Claude input hook; merge-companion re-checks before skill changes.
        self.assertEqual(len(hooks), 1)
        cmds = [h["command"] for entry in hooks for h in entry["hooks"]]
        self.assertFalse(any(install_hooks.PROMPT_PENDING_MERGE_MARKER in c for c in cmds))
        self.assertFalse(any(install_hooks.HOOK_MARKER in c for c in cmds))
        self.assertTrue(any(install_hooks.SESSION_INTENT_MARKER in c for c in cmds))
        self.assertFalse(any(install_hooks.WEB_SEARCH_FIRST_MARKER in c for c in cmds))
        allow = settings["permissions"]["allow"]
        for skill_name in _expected_ghost_alice_skill_names():
            with self.subTest(skill_name=skill_name):
                self.assertIn(f"Skill({skill_name})", allow)

    def test_prompt_submit_routing_has_one_owner(self):
        """Intake owns routing; no retired input hook is installed beside it."""
        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                self._write_settings(platform, {})
                result = install_hooks.install_hook(platform)
                self.assertEqual(result.legacy_status, "installed")

                settings = self._read_settings(platform)
                event = hook_definitions.resolve_hook_event("on_prompt_submit", platform)
                hooks = settings["hooks"][event]
                marker_order = []
                for entry in hooks:
                    command = " ".join(hook.get("command", "") for hook in entry.get("hooks", []))
                    if install_hooks.PROMPT_PENDING_MERGE_MARKER in command:
                        marker_order.append("pending-merge")
                    elif install_hooks.SESSION_INTENT_MARKER in command:
                        marker_order.append("session-intent")
                    elif install_hooks.HOOK_MARKER in command:
                        marker_order.append("task-router-reminder")
                    elif install_hooks.WEB_SEARCH_FIRST_MARKER in command:
                        marker_order.append("web-search-first")

                expected = ["session-intent"]
                self.assertEqual(marker_order, expected)
                self.assertEqual(install_hooks.check_status_detail(platform).legacy_status, 'installed')

    def test_install_replaces_legacy_pre_tool_checkpoint_marker(self):
        """Replace managed pre-tool checkpoint entries with the configured marker."""
        legacy_marker = f"[{'action'}-{'gate'}] pre-tool-check"
        self._write_settings(
            "codex",
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": f"legacy command # {legacy_marker}",
                                }
                            ],
                        }
                    ]
                }
            },
        )

        result = install_hooks.install_hook("codex")

        self.assertEqual(result.legacy_status, "installed")
        settings = self._read_settings("codex")
        commands = [
            hook.get("command", "")
            for entry in settings["hooks"]["PreToolUse"]
            for hook in entry.get("hooks", [])
        ]
        self.assertFalse(any(legacy_marker in command for command in commands))
        self.assertEqual(
            sum(install_hooks.TOOL_CHECKPOINT_MARKER in command for command in commands),
            1,
        )

    def test_install_uses_runtime_shared_dir_for_generated_hook_commands(self):
        """Installed hook commands reference runtime _shared, not the source checkout."""
        self._write_settings("claude", {})
        runtime_shared = self._create_runtime_shared_dir()
        source_shared = Path(install_hooks.__file__).resolve().parent.as_posix()

        with patch.dict(os.environ, {"GHOST_ALICE_HOOK_SHARED_DIR": str(runtime_shared)}):
            result = install_hooks.install_hook("claude")

        self.assertEqual(result.legacy_status, "installed")
        settings = self._read_settings("claude")
        commands = [
            hook.get("command", "")
            for entries in settings["hooks"].values()
            for entry in entries
            for hook in entry.get("hooks", [])
        ]
        joined = "\n".join(
            _visible_and_runner_payload_text(command)
            for command in commands
        ).replace("\\", "/")
        self.assertIn(runtime_shared.as_posix(), joined)
        self.assertIn((runtime_shared / "io_trace_hook.py").as_posix(), joined)
        self.assertNotIn(source_shared, joined)

    def test_cli_defaults_to_runtime_shared_dir_when_platform_shared_is_available(self):
        """Direct CLI execution uses the shared runtime core even when platform _shared exists."""
        self._write_settings("claude", {})
        self._write_codex_node_runtime()
        platform_shared = self._create_runtime_shared_dir(
            self.fake_home / ".claude" / "skills" / "_shared"
        )
        runtime_shared = self._create_runtime_shared_dir(
            self.fake_home / ".ghost-alice" / "runtime" / "current" / "_shared"
        )
        source_shared = Path(install_hooks.__file__).resolve().parent.as_posix()

        with patch.dict(os.environ, {install_hooks.HOOK_SHARED_DIR_ENV: ""}):
            with patch.object(sys, "argv", ["install_hooks.py", "--platform", "claude"]):
                result = install_hooks.main()

        self.assertEqual(result, 0)
        settings = self._read_settings("claude")
        commands = [
            hook.get("command", "")
            for entries in settings["hooks"].values()
            for entry in entries
            for hook in entry.get("hooks", [])
        ]
        joined = "\n".join(
            _visible_and_runner_payload_text(command)
            for command in commands
        ).replace("\\", "/")
        self.assertIn(runtime_shared.as_posix(), joined)
        self.assertIn((runtime_shared / "io_trace_hook.py").as_posix(), joined)
        self.assertNotIn(platform_shared.as_posix(), joined)
        self.assertNotIn(source_shared, joined)

    def test_cli_agent_visibility_status_writes_runtime_config_and_reports_profile(self):
        """--agent-visibility is stored as runtime config separate from hook status."""
        self._create_platform_dir("claude")

        output = io.StringIO()
        with patch.object(sys, "argv", [
            "install_hooks.py",
            "--platform",
            "claude",
            "--status",
            "--agent-visibility",
            "dynamic",
        ]):
            with contextlib.redirect_stdout(output):
                result = install_hooks.main()

        config_path = self.fake_home / ".ghost-alice" / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(result, 0)
        self.assertEqual(config["agent_visibility"]["profile"], "dynamic")
        self.assertEqual(config["strict_session_log"]["mode"], "always")
        self.assertIn("Agent visibility: profile=dynamic", output.getvalue())
        self.assertIn("Strict session log: mode=always", output.getvalue())

    def test_cli_visibility_alias_writes_runtime_config_and_reports_profile(self):
        """--visibility is the short spelling for the same runtime preference."""
        self._create_platform_dir("claude")

        output = io.StringIO()
        with patch.object(sys, "argv", [
            "install_hooks.py",
            "--platform",
            "claude",
            "--status",
            "--visibility",
            "minimal",
        ]):
            with contextlib.redirect_stdout(output):
                result = install_hooks.main()

        config_path = self.fake_home / ".ghost-alice" / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(result, 0)
        self.assertEqual(config["agent_visibility"]["profile"], "minimal")
        self.assertEqual(config["strict_session_log"]["mode"], "always")
        self.assertIn("Agent visibility: profile=minimal", output.getvalue())
        self.assertIn("Strict session log: mode=always", output.getvalue())

    def test_cli_install_prints_agent_visibility_guidance(self):
        """Install output reports the dynamic default and runtime adjustment method."""
        self._create_platform_dir("codex")
        self._write_codex_node_runtime()

        output = io.StringIO()
        with patch.object(sys, "argv", [
            "install_hooks.py",
            "--platform",
            "codex",
        ]):
            with contextlib.redirect_stdout(output):
                result = install_hooks.main()

        text = output.getvalue()
        self.assertEqual(result, 0)
        self.assertIn("Agent visibility: profile=dynamic", text)
        self.assertIn("Default profile is dynamic unless --visibility overrides it.", text)
        self.assertIn("--agent-visibility remains accepted for compatibility.", text)
        self.assertIn("Profiles adjust user-facing governance message volume only", text)
        # Codex has no /visibility command; S71 and S72 retired its input hook.
        self.assertNotIn("in trusted Codex sessions", text)
        self.assertIn("Claude Code: /visibility strict|dynamic|minimal", text)

    def test_cli_install_fails_when_node_runtime_is_missing(self):
        """Hook-enabled installs fail before writing Node-backed tool-checkpoint commands without node."""
        self._create_platform_dir("claude")
        original_which = shutil.which

        def fake_which(command: str) -> str | None:
            if command in {"node", "node.exe"}:
                return None
            return original_which(command)

        output = io.StringIO()
        with patch.object(install_hooks.shutil, "which", side_effect=fake_which):
            with patch.object(sys, "argv", [
                "install_hooks.py",
                "--platform",
                "claude",
            ]):
                with contextlib.redirect_stdout(output):
                    result = install_hooks.main()

        text = output.getvalue()
        self.assertEqual(result, 1)
        self.assertIn("Node.js runtime is required for Claude Code hook enforcement", text)
        self.assertIn("For full capability, install Node.js:", text)
        self.assertIn("https://nodejs.org/en/download", text)
        self.assertFalse((self.fake_home / ".claude" / "settings.json").exists())
        self.assertIn("Claude Code: /visibility strict|dynamic|minimal", text)
        self.assertIn("Hook execution, governance gates, and strict session logging remain unchanged.", text)

    def test_cli_install_uses_codex_configured_node_when_path_node_is_missing(self):
        """Hook-enabled installs can use the Codex-managed node runtime when PATH lacks node."""
        configured_node = self._write_codex_node_runtime()
        original_which = shutil.which

        def fake_which(command: str) -> str | None:
            if command in {"node", "node.exe"}:
                return None
            return original_which(command)

        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                self._create_platform_dir(platform)
                output = io.StringIO()
                with patch.object(install_hooks.shutil, "which", side_effect=fake_which):
                    with patch.object(sys, "argv", [
                        "install_hooks.py",
                        "--platform",
                        platform,
                    ]):
                        with contextlib.redirect_stdout(output):
                            result = install_hooks.main()

                self.assertEqual(result, 0, msg=output.getvalue())
                settings = self._read_settings(platform)
                pre_tool_key = hook_definitions.resolve_hook_event("pre_tool_use", platform)
                command = _visible_and_runner_payload_text(
                    settings["hooks"][pre_tool_key][0]["hooks"][0]["command"]
                )
                self.assertIn(install_hooks.runtime_config.HOOK_NODE_SENTINEL, command)
                self.assertNotIn(configured_node.as_posix(), command)
                runtime = install_hooks.runtime_config.load_config(env={}, home=self.fake_home)
                self.assertEqual(
                    Path(runtime["hook_runtime"]["node"][platform]).resolve(),
                    configured_node.resolve(),
                )
                self.assertIn("For full capability, install Node.js:", output.getvalue())
                self.assertIn("https://nodejs.org/en/download", output.getvalue())

    @unittest.skipUnless(os.name == "nt", "System32 hook smoke is Windows-specific")
    def test_installed_tool_checkpoint_hooks_run_from_system32_for_both_platforms(self):
        node = shutil.which("node.exe") or shutil.which("node")
        if not node:
            self.skipTest("node is required to execute the installed hook dispatcher")
        system32 = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32"
        if not system32.is_dir():
            self.skipTest(f"System32 directory is unavailable: {system32}")

        intent_root = self.fake_home / "session-intent"
        source_shared = Path(install_hooks.__file__).parent
        hook_env = os.environ.copy()
        hook_env.update({
            "HOME": str(self.fake_home),
            "USERPROFILE": str(self.fake_home),
            "CODEX_HOME": str(self.fake_home / ".codex"),
            "CLAUDE_CONFIG_DIR": str(self.fake_home / ".claude"),
            install_hooks.HOOK_SHARED_DIR_ENV: str(source_shared),
            "GHOST_ALICE_AGENT_VISIBILITY": "minimal",
            "GHOST_ALICE_NODE": "",
            "NODE_REPL_NODE_PATH": "",
        })
        hook_env.pop("GHOST_ALICE_PLATFORM", None)

        with (
            patch.dict(os.environ, hook_env, clear=True),
            patch.object(install_hooks, "_session_intent_root", return_value=intent_root),
        ):
            for platform in ("claude", "codex"):
                with self.subTest(platform=platform):
                    self._create_platform_dir(platform)
                    self.assertEqual(
                        install_hooks.install_hook(platform, node_runtime=node).legacy_status,
                        "installed",
                    )
                    settings = self._read_settings(platform)
                    pre_tool = hook_definitions.resolve_hook_event("pre_tool_use", platform)
                    command = next(
                        hook["command"]
                        for entry in settings["hooks"][pre_tool]
                        for hook in entry.get("hooks", [])
                        if install_hooks.TOOL_CHECKPOINT_MARKER in hook.get("command", "")
                    )
                    session_id = f"s-system32-{platform}"
                    _write_session_intent_preflight(
                        self.fake_home,
                        platform,
                        session_id,
                        session_intent_root=intent_root,
                    )
                    request = json.dumps({
                        "session_id": session_id,
                        "hook_event_name": "PreToolUse",
                        "tool_name": "Read",
                        "tool_input": {"file_path": "README.md"},
                        "cwd": str(system32),
                    })

                    results = [
                        subprocess.run(
                            command,
                            shell=True,
                            cwd=system32,
                            input=request,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            env=hook_env,
                            check=False,
                        )
                        for _ in range(2)
                    ]

                    for result in results:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        json.loads(result.stdout)
                        self.assertEqual(result.stderr, "")
                    self.assertEqual(json.loads(results[-1].stdout), {})

    def test_agent_visibility_env_does_not_change_generated_hook_command(self):
        hook_key = hook_definitions.resolve_hook_event("on_prompt_submit", "claude")
        with patch.dict(os.environ, {"GHOST_ALICE_AGENT_VISIBILITY": "strict"}):
            strict_command = install_hooks._entry_command(install_hooks._platform_session_intent_entry("claude", hook_key))
        with patch.dict(os.environ, {"GHOST_ALICE_AGENT_VISIBILITY": "minimal"}):
            minimal_command = install_hooks._entry_command(install_hooks._platform_session_intent_entry("claude", hook_key))

        self.assertEqual(strict_command, minimal_command)

    def test_install_into_nonexistent_settings(self):
        """Install hooks when the settings file is absent."""
        self._create_platform_dir("claude")
        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "installed")

        settings = self._read_settings("claude")
        self.assertIn("hooks", settings)
        self.assertIn("UserPromptSubmit", settings["hooks"])

    def test_install_preserves_existing_settings(self):
        """Preserve existing settings keys."""
        self._write_settings("claude", {
            "autoUpdatesChannel": "latest",
            "customKey": "customValue",
            "permissions": {"allow": ["Skill(custom-local-skill)"]},
        })
        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "installed")

        settings = self._read_settings("claude")
        self.assertEqual(settings["autoUpdatesChannel"], "latest")
        self.assertEqual(settings["customKey"], "customValue")
        self.assertIn("Skill(custom-local-skill)", settings["permissions"]["allow"])
        self.assertIn("Skill(verification-before-completion)", settings["permissions"]["allow"])
        self.assertEqual(
            settings["permissions"]["allow"].count("Skill(verification-before-completion)"),
            1,
        )

    def test_install_adds_only_manifest_verified_addon_skill_permissions(self):
        """Claude permissions include verified addon targets, not arbitrary installed dirs."""
        addon_source = self._create_addon_source()
        unverified_skill = self.fake_home / ".agents" / "skills" / "unverified-addon"
        unverified_skill.mkdir(parents=True)
        (unverified_skill / "SKILL.md").write_text("# unverified\n", encoding="utf-8")
        self._write_settings("claude", {
            "permissions": {"allow": ["Skill(custom-local-skill)", "Skill(task-router)"]},
        })

        with patch.object(install_hooks, "_discover_ghost_alice_skill_names_from_catalog", return_value=[]):
            self.assertEqual(install_hooks.install_hook("claude", addon_sources=[addon_source]).legacy_status, "installed")
        self.assertEqual(self._read_settings("claude")["permissions"]["allow"],
                         ["Skill(custom-local-skill)", "Skill(task-router)", "Skill(demo-addon)"])
        result = install_hooks.install_hook("claude", addon_sources=[addon_source])

        self.assertEqual(result.legacy_status, "installed")
        allow = self._read_settings("claude")["permissions"]["allow"]
        self.assertIn("Skill(verification-before-completion)", allow)
        self.assertIn("Skill(demo-addon)", allow)
        self.assertIn("Skill(custom-local-skill)", allow)
        self.assertNotIn("Skill(unverified-addon)", allow)
        self.assertEqual(allow.count("Skill(demo-addon)"), 1)
        receipt = json.loads((self.fake_home / '.ghost-alice/addon-permissions/claude-v2.json').read_text())
        self.assertFalse(receipt['core']['task-router'])
        self.assertTrue(receipt['core']['writing-plans'])
        self.assertTrue(receipt['addons']['demo-addon']['demo-addon'])

        self.assertEqual(
            install_hooks.install_hook("claude", addon_sources=[addon_source]).legacy_status,
            "already",
        )
        status = install_hooks.check_status_detail(
            "claude",
            addon_sources=[addon_source],
        )
        self.assertEqual(status.status_token, "HOOK_INSTALLED_OK")
        self.assertIn(
            "skill-permission:demo-addon",
            status.details["installed"],
        )

    def test_install_preserves_non_managed_bash_permissions(self):
        """The installer does not remove unmanaged Bash allow rules."""
        self._write_settings("claude", {
            "permissions": {
                "allow": [
                    "Skill(custom-local-skill)",
                    "Bash(rg ghost-alice README.md)",
                ],
            },
        })

        result = install_hooks.install_hook("claude")

        self.assertEqual(result.legacy_status, "installed")
        allow = self._read_settings("claude")["permissions"]["allow"]
        self.assertIn("Skill(custom-local-skill)", allow)
        self.assertIn("Bash(rg ghost-alice README.md)", allow)

    def test_install_preserves_other_hooks(self):
        """Preserve existing hooks without managed markers."""
        existing_hook = {
            "matcher": "*.py",
            "hooks": [{"type": "command", "command": "echo 'other hook'"}],
        }
        self._write_settings("claude", {
            "hooks": {"UserPromptSubmit": [existing_hook]},
        })
        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "installed")

        settings = self._read_settings("claude")
        hooks = settings["hooks"]["UserPromptSubmit"]
        # Existing 1 + session-intent-analyzer = 2.
        self.assertEqual(len(hooks), 2)
        self.assertEqual(hooks[0]["matcher"], "*.py")

    def test_install_creates_backup(self):
        """Create a .json.bak backup file during install."""
        self._write_settings("claude", {"existing": True})
        install_hooks.install_hook("claude")

        backup = self.fake_home / ".claude" / "settings.json.bak"
        self.assertTrue(backup.exists())
        with open(backup, "r", encoding="utf-8") as f:
            backup_data = json.load(f)
        self.assertTrue(backup_data["existing"])


class TestIdempotency(TempHomeTestCase):
    """Idempotency tests."""

    def test_skip_when_already_installed(self):
        """Return 'already' and leave files unchanged when all hooks already exist."""
        # First install adds UserPromptSubmit + PostToolUse.
        self._write_settings("claude", {})
        install_hooks.install_hook("claude")
        # Second call returns already because all hooks exist.
        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "already")

    def test_install_counts_replaced_stale_hooks(self):
        """Replacing stale copies of a hook counts each removed command."""
        stale = "echo old-intake # " + install_hooks.SESSION_INTENT_MARKER
        self._write_settings("claude", {"hooks": {"UserPromptSubmit": [{"matcher": "", "hooks": [
            {"type": "command", "command": stale}, {"type": "command", "command": stale + " v2"}]}]}})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            install_hooks.install_hook("claude")
        self.assertIn("Removed 2 stale session-intent-analyzer hook(s)", output.getvalue())

    def test_install_replaces_a_registration_that_pinned_a_node_path(self):
        """Before v0.2.2 the tool-checkpoint registration pinned a node path; install replaces it with the current command."""
        dispatcher = install_hooks._resolve_installed_hook_dispatcher()
        pinned = (f'"/opt/homebrew/Cellar/node/20.0.0/bin/node" "{dispatcher}" --platform claude --event PreToolUse '
                  '--hook tool-checkpoint --marker "[tool-checkpoint] pre-tool-check" --session-intent-root "/tmp/ledger"')
        old = install_hooks._hook_runner_command_entry(
            "tool-checkpoint", pinned, install_hooks.TOOL_CHECKPOINT_MARKER, platform_key="claude")
        self._write_settings("claude", {"hooks": {"PreToolUse": [old]}})
        install_hooks.install_hook("claude")
        commands = [hook["command"] for group in self._read_settings("claude")["hooks"]["PreToolUse"]
                    for hook in group["hooks"]]
        current = install_hooks._entry_command(install_hooks._platform_tool_checkpoint_entry("claude", "PreToolUse"))
        self.assertEqual(commands, [current])

    def test_double_install_no_duplicate(self):
        """Installing twice does not duplicate hooks."""
        self._write_settings("claude", {})
        install_hooks.install_hook("claude")
        install_hooks.install_hook("claude")

        settings = self._read_settings("claude")
        hooks = settings["hooks"]["UserPromptSubmit"]
        marker_count = sum(
            1 for entry in hooks
            for hook in entry.get("hooks", [])
            if install_hooks.HOOK_MARKER in hook.get("command", "")
        )
        self.assertEqual(marker_count, 0)
        registrations = [
            (event, hook_definitions.parse_hook_runner_command(hook["command"])["hook_id"])
            for event, groups in settings["hooks"].items()
            for group in groups for hook in group["hooks"]
        ]
        self.assertCountEqual(registrations, [
            ("UserPromptSubmit", "session-intent"),
            ("PreToolUse", "tool-checkpoint"),
            ("Stop", "completion"),
            ("SessionStart", "session-start"),
            ("SessionStart", "session-receipt"),
            ("PostToolUse", "io-trace"),
            ("PostToolUseFailure", "io-trace"),
        ])


class TestCommandStartBackups(TempHomeTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(install_destination.use(destination_fixture(
            self.fake_home, platform_dir=str(self.fake_home / '.claude'),
            skills_dir=str(self.fake_home / '.claude/skills'),
            ghost_root=str(self.fake_home / '.ghost-alice'))))

    def test_originally_absent_file_does_not_backup_an_intermediate_write(self):
        path = self._config_file('claude')
        sources = {path: None}
        install_hooks._write_settings(path, {'first': True}, backup_sources=sources)
        install_hooks._write_settings(path, {'second': True}, backup_sources=sources)
        self.assertEqual(json.loads(path.read_bytes()), {'second': True})
        self.assertFalse(path.with_suffix('.json.bak').exists())

    def test_explicit_backup_map_cannot_fall_back_to_current_bytes(self):
        path = self._write_settings('claude', {'before': True})
        original = path.read_bytes()
        with self.assertRaises(KeyError):
            install_hooks._write_settings(path, {'after': True}, backup_sources={})
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(path.with_suffix('.json.bak').exists())

    def test_snapshot_distinguishes_missing_file_from_dangling_link(self):
        path = self._config_file('claude')
        self.assertEqual(install_hooks.settings_backup_sources('claude'), {path: None})
        path.parent.mkdir(parents=True)
        self._symlink_file_or_skip(path, self.fake_home / 'missing-target')
        with self.assertRaises(FileNotFoundError):
            install_hooks.settings_backup_sources('claude')
        self.assertTrue(path.is_symlink())
        self.assertFalse(path.with_suffix('.json.bak').exists())


class TestUninstallHook(TempHomeTestCase):
    """Uninstall behavior tests."""

    def test_uninstall_recognizes_core_and_legacy_markers_without_entry_builders(self):
        for platform in ('claude', 'codex'):
            with self.subTest(platform=platform):
                markers = {
                    'UserPromptSubmit': [install_hooks.SESSION_INTENT_MARKER, *install_hooks.LEGACY_SESSION_INTENT_MARKERS],
                    'PreToolUse': [install_hooks.TOOL_CHECKPOINT_MARKER, *install_hooks.LEGACY_TOOL_CHECKPOINT_MARKERS],
                    'Stop': [install_hooks.STOP_HOOK_MARKER],
                    'SessionStart': [install_hooks.SESSION_START_MARKER, install_hooks.SESSION_RECEIPT_MARKER],
                    'PostToolUse': [install_hooks.IO_TRACE_MARKER],
                }
                if platform == 'claude':
                    markers['PostToolUseFailure'] = [install_hooks.IO_TRACE_MARKER]
                hooks = {event: [{'hooks': [{'type': 'command', 'command': f'echo stale # {marker}'}
                                            for marker in values]}] for event, values in markers.items()}
                hooks['Stop'][0]['hooks'].append({'type': 'command', 'command': 'echo independent'})
                self._write_settings(platform, {'hooks': hooks})
                with contextlib.ExitStack() as unavailable:
                    for name in ('_platform_session_intent_entry', '_platform_tool_checkpoint_entry',
                                 '_platform_stop_hook_entry', '_platform_session_start_entry',
                                 '_platform_session_receipt_entry', '_platform_io_trace_entry', '_resolve_node_runtime'):
                        unavailable.enter_context(patch.object(install_hooks, name,
                            side_effect=RuntimeError('entry source or runtime unavailable')))
                    result = install_hooks.uninstall_hook(platform)
                self.assertTrue(result.details['hooks_detached'])
                commands = [handler['command'] for groups in self._read_settings(platform)['hooks'].values()
                            for group in groups for handler in group['hooks']]
                self.assertEqual(commands, ['echo independent'])

    def test_uninstall_removes_hook(self):
        """Remove installed hooks."""
        self._write_settings("claude", {
            "hooks": {
                "UserPromptSubmit": [install_hooks.SESSION_INTENT_ENTRY],
            },
        })
        result = install_hooks.uninstall_hook("claude")
        self.assertEqual(result.legacy_status, "removed")

        settings = self._read_settings("claude")
        hooks = settings["hooks"]["UserPromptSubmit"]
        self.assertEqual(len(hooks), 0)

    def test_uninstall_counts_removed_hooks_not_groups(self):
        """The removal count is the number of removed hook commands, whatever groups hold them."""
        intake = install_hooks.SESSION_INTENT_ENTRY["hooks"][0]
        retired = {"type": "command", "command": "echo old # [web-search-first]"}
        self._write_settings("claude", {"hooks": {
            "UserPromptSubmit": [{"matcher": "", "hooks": [intake, dict(intake), retired]}]}})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(install_hooks.uninstall_hook("claude").legacy_status, "removed")
        self.assertIn("Removed 3 hook(s)", output.getvalue())

    def test_uninstall_preserves_other_hooks(self):
        """Preserve other hooks without managed markers."""
        other_hook = {
            "matcher": "",
            "hooks": [{"type": "command", "command": "echo 'keep me'"}],
        }
        self._write_settings("claude", {
            "hooks": {
                "UserPromptSubmit": [other_hook, install_hooks.SESSION_INTENT_ENTRY],
            },
        })
        result = install_hooks.uninstall_hook("claude")
        self.assertEqual(result.legacy_status, "removed")

        settings = self._read_settings("claude")
        hooks = settings["hooks"]["UserPromptSubmit"]
        self.assertEqual(len(hooks), 1)
        self.assertIn("keep me", hooks[0]["hooks"][0]["command"])

    def test_uninstall_when_no_hook(self):
        """Return not_found when no hooks exist."""
        self._write_settings("claude", {"hooks": {"UserPromptSubmit": []}})
        result = install_hooks.uninstall_hook("claude")
        self.assertEqual(result.legacy_status, "not_found")

    def test_uninstall_preserves_other_settings(self):
        """Preserve other settings keys during removal."""
        self._write_settings("claude", {
            "autoUpdatesChannel": "latest",
            "hooks": {
                "UserPromptSubmit": [install_hooks.SESSION_INTENT_ENTRY],
                "SessionStart": [],
            },
        })
        install_hooks.uninstall_hook("claude")

        settings = self._read_settings("claude")
        self.assertEqual(settings["autoUpdatesChannel"], "latest")
        self.assertIn("SessionStart", settings["hooks"])


class TestIoTraceFailedCallEvent(TempHomeTestCase):
    """The io-trace hook also registers on Claude Code's failure event."""

    # From the payload Claude Code 2.1.299 sent for a Bash call that changed a file and then exited 3.
    FAILED_CALL = {
        "session_id": "s-failed-call",
        "hook_event_name": "PostToolUseFailure",
        "tool_name": "Bash",
        "tool_input": {"command": "sh -c 'echo changed > touched.txt; exit 3'"},
        "tool_use_id": "toolu_fixture",
        "error": "Exit code 3",
        "is_interrupt": False,
        "duration_ms": 22,
    }
    UNMANAGED_HOOK = {"matcher": "", "hooks": [{"type": "command", "command": "echo keep-me"}]}

    def _audit_commands(self, platform: str, event: str) -> list[str]:
        groups = self._read_settings(platform)["hooks"].get(event, [])
        return [hook["command"] for group in groups for hook in group["hooks"]
                if install_hooks.IO_TRACE_MARKER in hook["command"]]

    def test_claude_install_registers_the_same_audit_command_on_both_events(self):
        self._write_settings("claude", {})
        install_hooks.install_hook("claude")
        on_success = self._audit_commands("claude", "PostToolUse")
        self.assertEqual(len(on_success), 1)
        self.assertEqual(self._audit_commands("claude", "PostToolUseFailure"), on_success)
        # An empty matcher matches every tool, so a failed call of any tool runs the hook.
        groups = self._read_settings("claude")["hooks"]["PostToolUseFailure"]
        self.assertEqual([group["matcher"] for group in groups], [""])

    def test_status_reports_each_partial_state_of_the_two_events(self):
        self._write_settings("claude", {})
        install_hooks.install_hook("claude")
        installed = self._read_settings("claude")
        stale = [{"matcher": "", "hooks": [{"type": "command", "command": f"echo old # {install_hooks.IO_TRACE_MARKER}"}]}]
        cases = (("PostToolUse", [], "HOOK_MISSING", "missing"),
                 ("PostToolUseFailure", [], "HOOK_MISSING", "missing"),
                 ("PostToolUse", stale, "HOOK_INSTALLED_DRIFT", "drifted"),
                 ("PostToolUseFailure", stale, "HOOK_INSTALLED_DRIFT", "drifted"))
        for event, groups, token, detail in cases:
            with self.subTest(event=event, token=token):
                settings = json.loads(json.dumps(installed))
                settings["hooks"][event] = groups
                self._write_settings("claude", settings)
                status = install_hooks.check_status_detail("claude")
                self.assertEqual(status.status_token, token)
                self.assertEqual(status.details[detail], ["io-trace"])

    def test_codex_install_adds_no_failure_event(self):
        self._create_platform_dir("codex")
        install_hooks.install_hook("codex")
        self.assertEqual(len(self._audit_commands("codex", "PostToolUse")), 1)
        self.assertNotIn("PostToolUseFailure", self._read_settings("codex")["hooks"])

    def test_the_registered_command_writes_a_row_for_a_failed_call(self):
        self._write_settings("claude", {})
        install_hooks.install_hook("claude")
        env = os.environ.copy()
        env["HOME"] = str(self.fake_home)
        result = _run_hook_command(self._audit_commands("claude", "PostToolUseFailure")[0],
                                   input_text=json.dumps(self.FAILED_CALL), env=env)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        rows = (self.fake_home / ".ghost-alice" / "io-trace.jsonl").read_text(encoding="utf-8").splitlines()
        row = json.loads(rows[-1])
        self.assertEqual((row["platform"], row["session"], row["tool"], row["pattern"]),
                         ("claude", "s-failed-call", "Bash", self.FAILED_CALL["tool_input"]["command"]))

    def test_an_update_adds_the_event_once_and_keeps_an_unmanaged_hook(self):
        self._write_settings("claude", {})
        install_hooks.install_hook("claude")
        settings = self._read_settings("claude")
        settings["hooks"]["PostToolUseFailure"] = [self.UNMANAGED_HOOK]
        self._write_settings("claude", settings)
        self.assertEqual(install_hooks.check_status("claude"), "missing")

        install_hooks.install_hook("claude")
        self.assertEqual(install_hooks.install_hook("claude").legacy_status, "already")

        self.assertEqual(install_hooks.check_status("claude"), "installed")
        self.assertEqual(self._audit_commands("claude", "PostToolUseFailure"),
                         self._audit_commands("claude", "PostToolUse"))
        commands = [hook["command"] for group in self._read_settings("claude")["hooks"]["PostToolUseFailure"]
                    for hook in group["hooks"]]
        self.assertIn("echo keep-me", commands)

    def test_install_replaces_a_stale_command_on_the_event(self):
        self._write_settings("claude", {})
        install_hooks.install_hook("claude")
        settings = self._read_settings("claude")
        settings["hooks"]["PostToolUseFailure"] = [
            {"matcher": "", "hooks": [{"type": "command", "command": f"echo old # {install_hooks.IO_TRACE_MARKER}"}]}]
        self._write_settings("claude", settings)

        install_hooks.install_hook("claude")

        self.assertEqual(self._audit_commands("claude", "PostToolUseFailure"),
                         self._audit_commands("claude", "PostToolUse"))

    def test_uninstall_removes_the_audit_hook_from_both_events_and_keeps_an_unmanaged_hook(self):
        self._write_settings("claude", {"hooks": {"PostToolUseFailure": [self.UNMANAGED_HOOK]}})
        install_hooks.install_hook("claude")
        self.assertEqual(len(self._audit_commands("claude", "PostToolUseFailure")), 1)

        self.assertEqual(install_hooks.uninstall_hook("claude").legacy_status, "removed")

        self.assertEqual(self._audit_commands("claude", "PostToolUse"), [])
        self.assertEqual(self._audit_commands("claude", "PostToolUseFailure"), [])
        commands = [hook["command"] for group in self._read_settings("claude")["hooks"]["PostToolUseFailure"]
                    for hook in group["hooks"]]
        self.assertEqual(commands, ["echo keep-me"])


class TestAddonHookRemovalWithoutHooks(TempHomeTestCase):
    def test_missing_hook_object_is_idempotent_and_preserves_settings(self):
        removers = ((install_hooks.remove_addon_hook, '[addon:hookaddon] obs'),)
        for platform in ('claude', 'codex'):
            for settings in ({}, {'theme': 'dark', 'permissions': {'allow': ['Read']}}):
                for remove, marker in removers:
                    for dry_run in (False, True):
                        with self.subTest(platform=platform, settings=settings, remove=remove.__name__, dry_run=dry_run):
                            path = self._write_settings(platform, settings)
                            before = _tree_snapshot(self.fake_home)
                            with patch.object(install_hooks, '_write_removed_hook_settings') as write:
                                self.assertEqual(remove(marker, platform_key=platform, dry_run=dry_run), 0)
                                self.assertEqual(remove(marker, platform_key=platform, dry_run=dry_run), 0)
                            write.assert_not_called()
                            self.assertEqual(json.loads(path.read_text()), settings)
                            self.assertEqual(_tree_snapshot(self.fake_home), before)


class TestCheckStatus(TempHomeTestCase):
    """Status check tests."""

    def test_unavailable_io_trace_source_is_optional_until_the_source_returns(self):
        self._create_platform_dir('claude')
        with patch.object(install_hooks, '_resolve_io_trace_script', return_value=''):
            install_hooks.install_hook('claude')
            self.assertEqual(install_hooks.check_status_detail('claude').legacy_status, 'installed')
        status = install_hooks.check_status_detail('claude')
        self.assertEqual(status.legacy_status, 'missing')
        self.assertEqual(status.details['missing'], ['io-trace'])

    def test_status_installed(self):
        """Return installed when the full hook suite is installed."""
        self._write_settings("claude", {})
        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "installed")

        result = install_hooks.check_status("claude")
        self.assertEqual(result, "installed")

    def test_status_reports_missing_verified_addon_skill_permission(self):
        """Status reports drift when a managed addon Skill permission is removed."""
        addon_source = self._create_addon_source()
        self._write_settings("claude", {})
        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "installed")

        status = install_hooks.check_status_detail(
            "claude",
            addon_sources=[addon_source],
        )

        self.assertEqual(status.status_token, "HOOK_MISSING")
        self.assertEqual(status.legacy_status, "missing")
        self.assertIn("skill-permission:demo-addon", status.details["missing"])

    def test_status_detail_reports_drift_when_marker_exists_but_command_differs(self):
        """Marker presence with command mismatch is command drift, not absence."""
        self._write_settings("claude", {})
        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "installed")
        settings = self._read_settings("claude")
        for entry in settings["hooks"]["UserPromptSubmit"]:
            for hook in entry.get("hooks", []):
                command = hook.get("command", "")
                if install_hooks.SESSION_INTENT_MARKER in command:
                    hook["command"] = command + " --external-change"
        self._write_settings("claude", settings)

        status = install_hooks.check_status_detail("claude")

        self.assertEqual(status.status_token, "HOOK_INSTALLED_DRIFT")
        self.assertEqual(status.legacy_status, "missing")
        self.assertEqual(status.details["drifted"], ["session-intent"])
        self.assertNotEqual(status.status_label, install_hooks.STATUS_LABELS["missing"])

    def test_status_detail_reports_codex_feature_flag_disabled(self):
        """Codex hooks.json with feature flag off is config disabled, not missing."""
        self._create_platform_dir("codex")
        result = install_hooks.install_hook("codex")
        self.assertEqual(result.legacy_status, "installed")
        self._codex_config_toml().write_text("[features]\nhooks = false\n", encoding="utf-8")

        status = install_hooks.check_status_detail("codex")

        self.assertEqual(status.status_token, "HOOK_CONFIG_DISABLED")
        self.assertEqual(status.legacy_status, "missing")
        self.assertIsNone(status.missing_reason)

    def test_status_detail_reports_missing_reason_for_absent_config(self):
        """Absent config file is reported as config_file_absent."""
        self._create_platform_dir("claude")

        status = install_hooks.check_status_detail("claude")

        self.assertEqual(status.status_token, "HOOK_MISSING")
        self.assertEqual(status.legacy_status, "missing")
        self.assertEqual(status.missing_reason, "config_file_absent")

    def test_status_missing_when_only_the_intake_hook_is_installed(self):
        """The intake hook alone does not count as the full hook suite."""
        self._write_settings("claude", {
            "hooks": {"UserPromptSubmit": [install_hooks.SESSION_INTENT_ENTRY]},
        })
        result = install_hooks.check_status("claude")
        self.assertEqual(result, "missing")

    def test_status_installed_for_codex_without_web_search_hook(self):
        """External evidence guidance is not a required input hook."""
        self._create_platform_dir("codex")
        self.assertEqual(install_hooks.install_hook("codex").legacy_status, "installed")
        settings = self._read_settings("codex")
        settings["hooks"]["UserPromptSubmit"] = [
            entry for entry in settings["hooks"]["UserPromptSubmit"]
            if not any(install_hooks.WEB_SEARCH_FIRST_MARKER in h.get("command", "") for h in entry["hooks"])
        ]
        self._write_settings("codex", settings)
        result = install_hooks.check_status("codex")
        self.assertEqual(result, "installed")

    def test_status_installed_for_claude_without_web_search_hook(self):
        """Claude Code does not install or require the web-search-first hook."""
        self._create_platform_dir("claude")
        self.assertEqual(install_hooks.install_hook("claude").legacy_status, "installed")
        settings = self._read_settings("claude")
        commands = [h["command"] for entry in settings["hooks"]["UserPromptSubmit"] for h in entry["hooks"]]
        self.assertFalse(any(install_hooks.WEB_SEARCH_FIRST_MARKER in c for c in commands))
        self.assertEqual(install_hooks.check_status("claude"), "installed")

    def test_status_missing_when_session_intent_hook_is_missing(self):
        """Missing session-intent-analyzer hook is missing."""
        self._write_settings("claude", {})
        install_hooks.install_hook("claude")
        self.assertEqual(install_hooks.check_status("claude"), "installed")
        settings = self._read_settings("claude")
        settings["hooks"]["UserPromptSubmit"] = []
        self._write_settings("claude", settings)
        status = install_hooks.check_status_detail("claude")
        self.assertEqual(status.status_token, "HOOK_MISSING")
        self.assertEqual(status.details["missing"], ["session-intent"])
        self.assertEqual(status.details["drifted"], [])

    def test_status_missing_when_session_start_hook_is_missing(self):
        """Missing SessionStart hook is missing."""
        self._write_settings("claude", {})
        install_hooks.install_hook("claude")
        self.assertEqual(install_hooks.check_status("claude"), "installed")
        settings = self._read_settings("claude")
        settings["hooks"]["SessionStart"] = [
            group for group in settings["hooks"]["SessionStart"]
            if not any(install_hooks.SESSION_START_MARKER in hook["command"] for hook in group["hooks"])
        ]
        self._write_settings("claude", settings)
        status = install_hooks.check_status_detail("claude")
        self.assertEqual(status.status_token, "HOOK_MISSING")
        self.assertEqual(status.details["missing"], ["session-start"])
        self.assertEqual(status.details["drifted"], [])

    def test_status_missing_when_io_trace_hook_is_missing(self):
        """Status identifies the missing Claude PostToolUse io-trace registration."""
        self._write_settings("claude", {})
        install_hooks.install_hook("claude")
        self.assertEqual(install_hooks.check_status("claude"), "installed")
        settings = self._read_settings("claude")
        settings["hooks"]["PostToolUse"] = []
        self._write_settings("claude", settings)
        status = install_hooks.check_status_detail("claude")
        self.assertEqual(status.status_token, "HOOK_MISSING")
        self.assertEqual(status.details["missing"], ["io-trace"])
        self.assertEqual(status.details["drifted"], [])

    def test_status_missing(self):
        """Return missing when no hooks exist."""
        self._write_settings("claude", {})
        result = install_hooks.check_status("claude")
        self.assertEqual(result, "missing")

    def test_status_no_settings_file(self):
        """Return missing when the settings file is absent."""
        self._create_platform_dir("claude")
        result = install_hooks.check_status("claude")
        self.assertEqual(result, "missing")


class TestPlatformSkip(TempHomeTestCase):
    """Framework-not-installed skip tests."""

    def test_install_skips_missing_platform(self):
        """Return skipped when the platform directory is absent."""
        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "skipped")

    def test_uninstall_skips_missing_platform(self):
        """Return skipped when the platform directory is absent."""
        result = install_hooks.uninstall_hook("codex")
        self.assertEqual(result.legacy_status, "skipped")

    def test_status_skips_missing_platform(self):
        """Return skipped when the platform directory is absent."""
        result = install_hooks.check_status("codex")
        self.assertEqual(result, "skipped")


class TestCodexUnixHookConfig(TempHomeTestCase):
    """macOS/Linux/WSL Codex hook config tests."""

    def test_install_codex_uses_hooks_json_and_enables_feature_flag(self):
        """Codex installs hooks.json and enables the config.toml feature flag."""
        self._create_platform_dir("codex")

        result = install_hooks.install_hook("codex")
        self.assertEqual(result.legacy_status, "installed")

        hooks_file = self.fake_home / ".codex" / "hooks.json"
        self.assertTrue(hooks_file.exists())
        hooks = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertIn("UserPromptSubmit", hooks["hooks"])
        self.assertIn("Stop", hooks["hooks"])
        self.assertIn("PostToolUse", hooks["hooks"])
        stop_cmds = [h["command"] for entry in hooks["hooks"]["Stop"] for h in entry["hooks"]]
        self.assertTrue(any(install_hooks.STOP_HOOK_MARKER in cmd for cmd in stop_cmds))
        stop_payloads = []
        for cmd in stop_cmds:
            if install_hooks.STOP_HOOK_MARKER not in cmd:
                continue
            result = _run_hook_command(cmd)
            self.assertEqual(result.returncode, 0)
            stop_payloads.append(json.loads(result.stdout))
        self.assertTrue(any(payload.get("continue") is True for payload in stop_payloads))
        self.assertFalse(any("systemMessage" in payload for payload in stop_payloads))

        prompt_cmds = [h["command"] for entry in hooks["hooks"]["UserPromptSubmit"] for h in entry["hooks"]]
        session_cmds = [h["command"] for entry in hooks["hooks"]["SessionStart"] for h in entry["hooks"]]
        self.assertFalse(any(install_hooks.PROMPT_PENDING_MERGE_MARKER in cmd for cmd in prompt_cmds))
        for marker, cmds in (
            (install_hooks.SESSION_INTENT_MARKER, prompt_cmds),
            (install_hooks.SESSION_START_MARKER, session_cmds),
            (install_hooks.SESSION_RECEIPT_MARKER, session_cmds),
        ):
            matching = [cmd for cmd in cmds if marker in cmd]
            self.assertEqual(len(matching), 1)
            input_text = json.dumps({"session_id": "installer-no-prompt"}) if marker == install_hooks.SESSION_INTENT_MARKER else None
            result = _run_hook_command(matching[0], input_text=input_text)
            self.assertEqual(result.returncode, 0)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["continue"], True)
            if marker in {install_hooks.SESSION_RECEIPT_MARKER, install_hooks.SESSION_INTENT_MARKER}:
                # A session start without host identity and intake without prompt text add no message.
                self.assertNotIn("systemMessage", payload)
                continue
            self.assertIn("systemMessage", payload, marker)
            self.assertNotIn("For the human user:", payload["systemMessage"])
            self.assertNotIn("Tech:", payload["systemMessage"])

        config_toml = self._codex_config_toml()
        self.assertTrue(config_toml.exists())
        self.assertIn("[features]", config_toml.read_text(encoding="utf-8"))
        self.assertIn("hooks = true", config_toml.read_text(encoding="utf-8"))
        self.assertNotIn("codex_hooks", config_toml.read_text(encoding="utf-8"))

    def test_codex_native_trust_key_uses_the_host_path_format(self):
        from pathlib import PurePosixPath, PureWindowsPath

        for path, expected in (
            (PureWindowsPath("D:/Example Home/.codex/hooks.json"), r"D:\Example Home\.codex\hooks.json"),
            (PureWindowsPath("//server/share/.codex/hooks.json"), r"\\server\share\.codex\hooks.json"),
            (PureWindowsPath("//?/d:/User/.codex/hooks.json"), r"\\?\d:\User\.codex\hooks.json"),
            (PurePosixPath("/home/test/.codex/hooks.json"), "/home/test/.codex/hooks.json"),
        ):
            with self.subTest(path=path):
                self.assertEqual(install_hooks._codex_hook_state_key(path, "PreToolUse", 1, 2),
                                 f"{expected}:pre_tool_use:1:2")

    def test_codex_reinstall_migrates_trust_without_overriding_user_choices(self):
        self._create_platform_dir("codex")
        install_hooks.install_hook("codex")
        hooks = self._config_file("codex")
        config = self._codex_config_toml()
        original = config.read_text(encoding="utf-8")
        state = tomllib.loads(original)["hooks"]["state"]
        self.assertEqual(len(state), 6)
        native = str(hooks)
        variant = native.replace("\\", "/") if os.name == "nt" else native.replace("/", "\\")
        legacy = original
        expected = {}
        for key, table in state.items():
            suffix = key.rsplit(":", 3)[1:]
            target = ":".join([native, *suffix])
            old = ":".join([variant, *suffix])
            expected[target] = table
            header = f'[hooks.state.{json.dumps(old)}]'
            if suffix[0] == "stop":
                header += ' # preserve me\nenabled = false\nuser_note = "keep"'
                table.update(enabled=False, user_note="keep")
            if suffix[0] == "pre_tool_use":
                legacy = legacy.replace(table["trusted_hash"], "user-changed-hash")
                table["trusted_hash"] = "user-changed-hash"
            legacy = legacy.replace(f'[hooks.state.{json.dumps(key)}]', header)
        config.write_text(legacy, encoding="utf-8")
        before = hooks.read_bytes()
        install_hooks.install_hook("codex")
        migrated = config.read_text(encoding="utf-8")
        self.assertEqual(tomllib.loads(migrated)["hooks"]["state"], expected)
        self.assertIn("# preserve me", migrated)
        self.assertEqual(hooks.read_bytes(), before)
        install_hooks.install_hook("codex")
        self.assertEqual(config.read_text(encoding="utf-8"), migrated)

    def test_codex_upgrade_preserves_disablement_when_bound_commands_change(self):
        self._create_platform_dir("codex")
        install_hooks.install_hook("codex")
        hooks = self._config_file("codex")
        config = self._codex_config_toml()
        original = config.read_text(encoding="utf-8")
        settings = self._read_settings("codex")
        for event, label in (("Stop", "stop"), ("PreToolUse", "pre_tool_use")):
            group = settings["hooks"][event][0]
            handler = group["hooks"][0]
            current = install_hooks._codex_command_hook_hash(event, group, handler)
            handler["command"] += " # previous version"
            previous = install_hooks._codex_command_hook_hash(event, group, handler)
            key = f"{hooks}:{label}:0:0"
            old = f"{hooks.as_posix()}:{label}:0:0"
            original = original.replace(json.dumps(key), json.dumps(old))
            original = original.replace(current, previous if event == "Stop" else "declined")
            original = original.replace(f'[hooks.state.{json.dumps(old)}]',
                                        f'[hooks.state.{json.dumps(old)}]\nenabled = false')
        self._write_settings("codex", settings)
        config.write_text(original, encoding="utf-8")
        install_hooks.install_hook("codex")
        state = tomllib.loads(config.read_text(encoding="utf-8"))["hooks"]["state"]
        group = self._read_settings("codex")["hooks"]["Stop"][0]
        expected = install_hooks._codex_command_hook_hash("Stop", group, group["hooks"][0])
        self.assertEqual(state[f"{hooks}:stop:0:0"], {"enabled": False, "trusted_hash": expected})
        self.assertEqual(state[f"{hooks}:pre_tool_use:0:0"], {"enabled": False, "trusted_hash": "declined"})

    def test_codex_upgrade_keeps_a_disabled_unbound_runner_disabled(self):
        self._create_platform_dir("codex")
        install_hooks.install_hook("codex")
        settings = self._read_settings("codex")
        handler = settings["hooks"]["Stop"][0]["hooks"][0]
        argv = shlex.split(handler["command"], comments=True)
        self.assertEqual(argv[-2], "--binding-b64")
        handler["command"] = shlex.join(argv[:-2])
        parsed = install_hooks.hook_definitions.parse_hook_runner_command(handler["command"])
        self.assertIsNone(parsed["binding"])
        self._write_settings("codex", settings)
        key = f'{self._config_file("codex")}:stop:0:0'
        config = self._codex_config_toml()
        config.write_text(f'[hooks.state.{json.dumps(key)}]\nenabled = false\ntrusted_hash = "declined"\n',
                          encoding="utf-8")
        install_hooks.install_hook("codex")
        state = tomllib.loads(config.read_text(encoding="utf-8"))["hooks"]["state"]
        self.assertEqual(state[key], {"enabled": False, "trusted_hash": "declined"})

    def test_codex_does_not_trust_a_marker_on_an_unrelated_event_or_windows_override(self):
        self._create_platform_dir("codex")
        install_hooks.install_hook("codex")
        settings = self._read_settings("codex")
        settings["hooks"]["PostToolUse"].append({"hooks": [{
            "type": "command", "command": "echo unrelated # " + install_hooks.STOP_HOOK_MARKER,
        }]})
        settings["hooks"]["Stop"][0]["hooks"][0]["commandWindows"] = "echo unrelated"
        self._write_settings("codex", settings)
        hooks = self._config_file("codex")
        config = self._codex_config_toml()
        config.write_text("", encoding="utf-8")
        install_hooks.install_hook("codex")
        state = tomllib.loads(config.read_text(encoding="utf-8"))["hooks"]["state"]
        self.assertNotIn(f"{hooks}:post_tool_use:1:0", state)
        if install_hooks._running_on_windows():
            self.assertNotIn(f"{hooks}:stop:0:0", state)

    def test_codex_duplicate_predecessors_do_not_grant_trust_to_a_replacement(self):
        self._create_platform_dir("codex")
        install_hooks.install_hook("codex")
        settings = self._read_settings("codex")
        groups = settings["hooks"]["Stop"]
        groups[0]["hooks"][0]["command"] += " # older"
        groups.append(json.loads(json.dumps(groups[0])))
        self._write_settings("codex", settings)
        hooks = self._config_file("codex")
        config = self._codex_config_toml()
        second = json.dumps(f"{hooks}:stop:1:0")
        config.write_text(config.read_text(encoding="utf-8") +
                          f'\n[hooks.state.{second}]\nenabled = false\ntrusted_hash = "declined"\n',
                          encoding="utf-8")
        install_hooks.install_hook("codex")
        state = tomllib.loads(config.read_text(encoding="utf-8"))["hooks"]["state"]
        self.assertNotIn(f"{hooks}:stop:1:0", state)
        self.assertEqual(state[f"{hooks}:stop:0:0"], {"enabled": False})

    def test_codex_replacement_separates_addons_with_the_same_runner_name(self):
        from test_addon_hooks import _make_addon

        self._create_platform_dir("codex")
        addons = [str(_make_addon(self.fake_home / name, [{
            "id": "watch", "event": "post_tool_use", "script": "hooks/obs.py",
        }], addon_id=name)) for name in ("alpha", "bravo")]
        install_hooks.install_hook("codex", addon_sources=addons)
        settings = self._read_settings("codex")
        hooks = self._config_file("codex")
        config = self._codex_config_toml()
        for group in settings["hooks"]["PostToolUse"][1:]:
            group["hooks"][0]["command"] += " # older"
        self._write_settings("codex", settings)
        key = json.dumps(f"{hooks}:post_tool_use:1:0")
        config.write_text(f'[hooks.state.{key}]\nenabled = false\ntrusted_hash = "declined"\n', encoding="utf-8")
        install_hooks.install_hook("codex", addon_sources=addons)
        state = tomllib.loads(config.read_text(encoding="utf-8"))["hooks"]["state"]
        self.assertEqual(state[f"{hooks}:post_tool_use:1:0"], {"enabled": False, "trusted_hash": "declined"})
        self.assertNotIn("enabled", state[f"{hooks}:post_tool_use:2:0"])

    def test_codex_fills_missing_hash_in_a_literal_disabled_table(self):
        key = r"C:\home\.codex\hooks.json:stop:0:0"
        original = f"[hooks.state.'{key}'] # local\nenabled = false\n"
        result, changed = install_hooks._merge_codex_hook_trust_state(
            original, {key: "new"}, previous_hashes={})
        self.assertTrue(changed)
        self.assertIn("# local", result)
        self.assertEqual(tomllib.loads(result)["hooks"]["state"],
                         {key: {"enabled": False, "trusted_hash": "new"}})

    def test_codex_replacement_moves_inline_state_past_an_unmanaged_handler(self):
        self._create_platform_dir("codex")
        install_hooks.install_hook("codex")
        hooks = self._config_file("codex")
        config = self._codex_config_toml()
        settings = self._read_settings("codex")
        groups = settings["hooks"]["Stop"]
        groups[0]["hooks"][0]["command"] += " # old"
        groups.append({"hooks": [{"type": "command", "command": "echo unmanaged"}]})
        self._write_settings("codex", settings)
        old = json.dumps(f"{hooks.as_posix()}:stop:0:0")
        other = json.dumps(f"{hooks}:stop:1:0")
        config.write_text(f'[hooks.state]\n{old} = {{enabled = false, trusted_hash = "declined"}}\n'
                          f'{other}.trusted_hash = "other"\n[user] # preserve\nname = "unchanged"\n',
                          encoding="utf-8")
        install_hooks.install_hook("codex")
        updated = config.read_text(encoding="utf-8")
        state = tomllib.loads(updated)["hooks"]["state"]
        self.assertEqual(self._read_settings("codex")["hooks"]["Stop"][0], groups[1])
        self.assertEqual(state[f"{hooks}:stop:0:0"], {"trusted_hash": "other"})
        self.assertEqual(state[f"{hooks}:stop:1:0"], {"enabled": False, "trusted_hash": "declined"})
        self.assertIn('[user] # preserve\nname = "unchanged"', updated)

    def test_codex_trust_leaves_invalid_state_unchanged(self):
        key = r"C:\home\.codex\hooks.json:stop:0:0"
        for content in ('hooks.state = false', 'hooks = 42', '[broken',
                        f'hooks.state.{json.dumps(key)} = "invalid"'):
            with self.subTest(content=content):
                self.assertEqual(install_hooks._merge_codex_hook_trust_state(
                    content, {key: "new"}, previous_hashes={}), (content, False))

    def test_codex_adds_a_missing_hook_beside_inline_native_and_user_entries(self):
        key = r"C:\home\.codex\hooks.json:stop:0:0"
        new = r"C:\home\.codex\hooks.json:pre_tool_use:0:0"
        native, old = json.dumps(key), json.dumps(key.replace("\\", "/"))
        for source in (
            f'hooks.state = {{ user = {{ note = "keep" }}, {native} = {{ enabled = false }} }}',
            f'[hooks.state]\nuser.note = "keep"\n{native}.enabled = false',
            f'[hooks.state]\nuser.note = "keep"\n{native} = {{}}\n{old} = {{ enabled = false }}',
        ):
            with self.subTest(source=source):
                result, changed = install_hooks._merge_codex_hook_trust_state(
                    source, {new: "added", key: "filled"}, previous_hashes={})
                self.assertTrue(changed)
                self.assertEqual(tomllib.loads(result)["hooks"]["state"], {
                    "user": {"note": "keep"}, new: {"trusted_hash": "added"},
                    key: {"enabled": False, "trusted_hash": "filled"},
                })

    def test_codex_migrates_disabled_dotted_and_inline_trust_without_duplicates(self):
        key = r"C:\home\.codex\hooks.json:stop:0:0"
        old = json.dumps(key.replace("\\", "/"))
        native = json.dumps(key)
        for form in (
            f'hooks.state.{old}.enabled = false\nhooks.state.{old}.trusted_hash = "old"',
            f'hooks.state = {{ {old} = {{ enabled = false, trusted_hash = "old" }} }}',
            f'[hooks.state]\n{old} = {{ enabled = false, trusted_hash = "old" }}',
            f'[hooks.state.{old}]\nenabled = false\ntrusted_hash = "old"\n'
            f'[hooks.state.{native}]\ntrusted_hash = "old"',
        ):
            with self.subTest(form=form):
                content = form + '\n[other] # unrelated\nkeep = "untouched"\n'
                result, changed = install_hooks._merge_codex_hook_trust_state(
                    content, {key: "new"}, previous_hashes={key: "old"},
                )
                self.assertTrue(changed)
                self.assertEqual(tomllib.loads(result)["hooks"]["state"],
                                 {key: {"trusted_hash": "new", "enabled": False}})
                self.assertIn('[other] # unrelated\nkeep = "untouched"', result)
                self.assertEqual(install_hooks._merge_codex_hook_trust_state(
                    result, {key: "new"}, previous_hashes={}), (result, False))

    def test_codex_duplicate_legacy_key_respects_existing_native_disabled_hook(self):
        self._create_platform_dir("codex")
        install_hooks.install_hook("codex")
        hooks = self._config_file("codex")
        config = self._codex_config_toml()
        original = config.read_text(encoding="utf-8")
        native = f"{hooks}:stop:0:0"
        other = native.replace("\\", "/") if os.name == "nt" else native.replace("/", "\\")
        state = tomllib.loads(original)["hooks"]["state"]
        existing = native if native in state else other
        original = original.replace(json.dumps(existing), json.dumps(other))
        original += f'\n[hooks.state.{json.dumps(native)}]\nenabled = false\ntrusted_hash = "user-choice"\n'
        config.write_text(original, encoding="utf-8")
        install_hooks.install_hook("codex")
        migrated = tomllib.loads(config.read_text(encoding="utf-8"))["hooks"]["state"]
        self.assertNotIn(other, migrated)
        self.assertEqual(migrated[native], {"enabled": False, "trusted_hash": "user-choice"})

    def test_install_codex_trusts_installed_ghost_alice_hooks(self):
        """Codex installs trusted hashes for every Ghost-ALICE hook it writes."""
        self._create_platform_dir("codex")

        result = install_hooks.install_hook("codex")
        self.assertEqual(result.legacy_status, "installed")

        settings_file = self.fake_home / ".codex" / "hooks.json"
        settings = json.loads(settings_file.read_text(encoding="utf-8"))
        event_labels = {
            "PreToolUse": "pre_tool_use",
            "PostToolUse": "post_tool_use",
            "SessionStart": "session_start",
            "Stop": "stop",
            "UserPromptSubmit": "user_prompt_submit",
        }
        managed_keys = []
        for event, entries in settings["hooks"].items():
            event_key = event_labels[event]
            for group_index, entry in enumerate(entries):
                for handler_index, hook in enumerate(entry.get("hooks", [])):
                    command = hook.get("command", "")
                    if "[hook-runner:" in command or "[io-trace] Ghost-ALICE" in command:
                        managed_keys.append(
                            f"{settings_file}:{event_key}:{group_index}:{handler_index}"
                        )

        config = tomllib.loads(self._codex_config_toml().read_text(encoding="utf-8"))
        hook_state = config["hooks"]["state"]
        self.assertEqual(set(hook_state), set(managed_keys))
        for key in managed_keys:
            trusted_hash = hook_state[key]["trusted_hash"]
            self.assertRegex(trusted_hash, r"^sha256:[0-9a-f]{64}$")

    def test_install_codex_trusts_verified_addons_without_trusting_marker_lookalikes(self):
        from test_addon_hooks import _make_addon

        self._create_platform_dir("codex")
        watcher = _make_addon(self.fake_home / "watcher", [{
            "id": "watch", "event": "on_session_start", "script": "hooks/obs.py",
        }], addon_id="watcher")
        observer = _make_addon(self.fake_home, [{
            "id": "obs", "event": "post_tool_use", "script": "hooks/obs.py",
        }])
        user_commands = {
            "SessionStart": "echo user # [addon:watcher] watch [hook-runner:watch]",
            "PostToolUse": "echo user # [addon:hookaddon] obs [hook-runner:obs]",
        }
        settings_file = self._write_settings("codex", {"hooks": {
            event: [{"hooks": [{"type": "command", "command": command}]}]
            for event, command in user_commands.items()
        }})
        install_hooks.install_hook("codex", addon_sources=[str(watcher), str(observer)])
        settings = self._read_settings("codex")
        state = tomllib.loads(self._codex_config_toml().read_text())["hooks"]["state"]
        verified_count = 0
        for event, label in (("SessionStart", "session_start"), ("PostToolUse", "post_tool_use")):
            for group_index, group in enumerate(settings["hooks"][event]):
                for handler_index, hook in enumerate(group["hooks"]):
                    key = f"{settings_file}:{label}:{group_index}:{handler_index}"
                    command = hook["command"]
                    if command == user_commands[event]:
                        self.assertNotIn(key, state, "marker text is not installation authority")
                    elif "[addon:" in command:
                        verified_count += 1
                        self.assertIn(key, state, "installed addon hook must be runnable without trust bypass")
                        self.assertEqual(state[key]["trusted_hash"],
                                         install_hooks._codex_command_hook_hash(event, group, hook))
        self.assertEqual(verified_count, 2)

    def test_codex_addon_reinstall_repairs_missing_trust_without_rewriting_hooks(self):
        from test_addon_hooks import _make_addon

        self._create_platform_dir("codex")
        adapter = _make_addon(self.fake_home, [{"id": "obs", "event": "post_tool_use", "script": "hooks/obs.py"}])
        install_hooks.install_hook("codex", addon_sources=[str(adapter)])
        hooks_file = self._config_file("codex")
        settings_bytes = hooks_file.read_bytes()
        key = f"{hooks_file}:post_tool_use:1:0"
        config_file = self._codex_config_toml()
        header = f"[hooks.state.{json.dumps(key)}]"
        config_file.write_text(re.sub(
            rf"(?ms)^{re.escape(header)}\n.*?(?=^\[|\Z)", "", config_file.read_text(),
        ))
        self.assertEqual(install_hooks.install_hook("codex", addon_sources=[str(adapter)]).legacy_status, "installed")
        self.assertIn(key, tomllib.loads(config_file.read_text())["hooks"]["state"])
        self.assertEqual(hooks_file.read_bytes(), settings_bytes)
        config_bytes = config_file.read_bytes()
        self.assertEqual(install_hooks.install_hook("codex", addon_sources=[str(adapter)]).legacy_status, "already")
        self.assertEqual(config_file.read_bytes(), config_bytes)

    def test_install_codex_trusts_current_project_config_layer(self):
        """Codex install marks the Ghost-ALICE project config layer as trusted."""
        self._create_platform_dir("codex")
        repo = self.fake_home / "repo" / "Ghost-ALICE"
        repo.mkdir(parents=True)

        with patch.object(install_hooks, "_repo_root_from_this_file", return_value=repo):
            destination = install_hooks._default_destination("codex")
            destination = __import__('dataclasses').replace(destination,
                core_source_root=str(Path(install_hooks.__file__).resolve().parents[1]),project_root=str(repo))
            result = install_hooks.install_hook("codex",destination=destination)
        self.assertEqual(result.legacy_status, "installed")

        project_key = str(repo.resolve())
        config = tomllib.loads(self._codex_config_toml().read_text(encoding="utf-8"))
        self.assertEqual(config["projects"][project_key]["trust_level"], "trusted")
        trace = self.fake_home / ".ghost-alice" / "install-state" / "codex-project-trust-change.json"
        self.assertTrue(trace.exists())
        data = json.loads(trace.read_text(encoding="utf-8"))
        self.assertEqual(data["kind"], "codex_project_trust")
        self.assertEqual(data["path"], self._codex_config_toml().as_posix())
        self.assertEqual(data["project_path"], project_key)
        self.assertEqual(data["before_state"], "missing")
        self.assertEqual(data["after_state"], "trusted")
        self.assertNotIn("raw_config", data)
        self.assertNotIn("content", data)

    def test_untrusted_project_changes_only_after_confirmation_for_that_project(self):
        self._create_platform_dir('codex')
        destination = install_hooks._default_destination('codex')
        project = str(Path(destination.project_root).resolve())
        config = self._codex_config_toml()
        original = f'[projects.{json.dumps(project)}]\ntrust_level = "untrusted"\n'
        for approval, expected in (('', 'untrusted'), ('/another-project', 'untrusted'), (project, 'trusted')):
            with self.subTest(approval=approval), patch.dict(os.environ, {'GHOST_ALICE_CONFIRMED_PROJECT_TRUST': approval}):
                config.write_text(original)
                with install_hooks.install_destination.use(destination):
                    install_hooks._ensure_codex_project_trusted()
                self.assertEqual(tomllib.loads(config.read_text())['projects'][project]['trust_level'], expected)

    def test_install_codex_hook_commands_keep_discovery_before_install_python_fallback(self):
        """A captured Homebrew minor is only a fallback, not a permanent runtime pin."""
        if os.name == "nt":
            self.skipTest("POSIX Homebrew path regression does not apply on Windows")
        self._create_platform_dir("codex")

        with patch.object(install_hooks.sys, "executable", VERSIONED_HOMEBREW_PYTHON):
            result = install_hooks.install_hook("codex")
        self.assertEqual(result.legacy_status, "installed")

        settings = self._read_settings("codex")
        command_surfaces: list[str] = []
        for groups in settings["hooks"].values():
            for entry in groups:
                for hook in entry.get("hooks", []):
                    command = hook.get("command", "")
                    command_surfaces.append(_visible_and_runner_payload_text(command))

        for command in command_surfaces:
            self.assertIn(VERSIONED_HOMEBREW_PYTHON, command)
            self.assertLess(command.index("${GHOST_ALICE_PYTHON:-}"), command.index(VERSIONED_HOMEBREW_PYTHON))
            self.assertLess(command.index("/bin/python3.[0-9]*"), command.index(VERSIONED_HOMEBREW_PYTHON))

    @unittest.skipIf(os.name == "nt", "POSIX launcher only")
    def test_hook_python_invocation_preserves_literal_script_and_argument_paths(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            literal = root / "space 'quote' $HOME `touch injected` \\literal"
            literal.mkdir()
            runtime = literal / "python"
            runtime.symlink_to(sys.executable)
            script = literal / "hook_profile_gate.py"
            script.write_text("import json, sys; print(json.dumps([sys.executable, __file__, sys.argv[1:]]))\n", encoding="utf-8")
            argument = str(literal / "input.json")
            with patch.dict(os.environ, {install_hooks.HOOK_SHARED_DIR_ENV: str(literal)}):
                resolved = install_hooks._resolve_hook_runner_script()
                command = install_hooks._hook_python_invocation(resolved, argument)
            result = subprocess.run(
                ["/bin/sh", "-c", command], cwd=root,
                env={"PATH": "/usr/bin:/bin", "HOME": str(root), "GHOST_ALICE_PYTHON": str(runtime)},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            actual_runtime, actual_script, actual_args = json.loads(result.stdout)
            self.assertEqual(Path(actual_runtime).resolve(), runtime.resolve())
            self.assertEqual([actual_script, actual_args], [str(script), [argument]])
            self.assertFalse((root / "injected").exists())

    @unittest.skipIf(os.name == "nt", "POSIX launcher only")
    def test_hook_python_invocation_retains_install_runtime_outside_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            # Shell metacharacters are valid filename bytes, not instructions.
            runtime = root / "python with 'quotes' $HOME $(touch injected)"
            runtime.symlink_to(sys.executable)
            hook_script = root / "hook.py"
            hook_script.write_text("print('fallback-probe')\n", encoding="utf-8")
            with patch.object(install_hooks.sys, "executable", str(runtime)):
                command = install_hooks._hook_python_invocation(hook_script)
            result = subprocess.run(
                ["/bin/sh", "-c", command],
                cwd=root,
                env={"PATH": "/usr/bin:/bin", "HOME": str(root)},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(result.stdout, "fallback-probe\n")
            launcher = shlex.split(command)[2]
            self.assertIn(install_hooks._quote_posix_arg(str(runtime)), launcher)
            self.assertFalse((root / "injected").exists())

    @unittest.skipIf(os.name == "nt", "POSIX launcher only")
    def test_hook_python_override_still_precedes_install_runtime(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            override = root / "override-python"
            override.write_text(
                "#!/bin/sh\nexport GHOST_OVERRIDE_PROBE=selected\n"
                f"exec {shlex.quote(sys.executable)} \"$@\"\n", encoding="utf-8")
            override.chmod(0o700)
            hook_script = root / "hook.py"
            hook_script.write_text("import os; print(os.environ.get('GHOST_OVERRIDE_PROBE', 'not-selected'))\n", encoding="utf-8")
            command = install_hooks._hook_python_invocation(hook_script)
            result = subprocess.run(
                ["/bin/sh", "-c", command],
                env={"PATH": "/usr/bin:/bin", "HOME": str(root), "GHOST_ALICE_PYTHON": str(override)},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(result.stdout.strip(), "selected")

    def test_hook_python_invocation_resolves_compatible_python_from_runtime_path(self):
        if os.name == "nt":
            self.skipTest("POSIX launcher test does not apply on Windows")
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash is required for POSIX launcher execution")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            bin_dir = temp_path / "bin"
            bin_dir.mkdir()
            called = temp_path / "called.txt"
            fake_python = bin_dir / "python3"
            fake_python.write_text(
                "\n".join([
                    f"#!{bash}",
                    'if [ "${1:-}" = "-c" ]; then',
                    '  case "${2:-}" in',
                    '    *"sys.version_info >= (3, 11)"*) exit 0 ;;',
                    "  esac",
                    "fi",
                    f'printf "%s\\n" "$@" > "{called}"',
                    "exit 0",
                    "",
                ]),
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            hook_script = temp_path / "hook.py"
            hook_script.write_text("# fixture\n", encoding="utf-8")

            with patch.object(install_hooks.sys, "executable", VERSIONED_HOMEBREW_PYTHON):
                command = install_hooks._hook_python_invocation(hook_script, "--flag")
            result = subprocess.run(
                [bash, "-c", command],
                env={"PATH": str(bin_dir), "HOME": str(temp_path)},
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(called.read_text(encoding="utf-8").splitlines(), [str(hook_script), "--flag"])

    def test_install_codex_preserves_existing_hook_state_when_trusting_hooks(self):
        """Codex hook auto-trust preserves unrelated hook state."""
        self._create_platform_dir("codex")
        config_toml = self._codex_config_toml()
        config_toml.write_text(
            '\n'.join([
                '[features]',
                'hooks = true',
                'multi_agent = true',
                '',
                '[hooks.state."user-hook:pre_tool_use:0:0"]',
                'enabled = false',
                'trusted_hash = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"',
                '',
            ]),
            encoding="utf-8",
        )

        result = install_hooks.install_hook("codex")
        self.assertEqual(result.legacy_status, "installed")

        config = tomllib.loads(config_toml.read_text(encoding="utf-8"))
        self.assertTrue(config["features"]["hooks"])
        self.assertTrue(config["features"]["multi_agent"])
        user_state = config["hooks"]["state"]["user-hook:pre_tool_use:0:0"]
        self.assertFalse(user_state["enabled"])
        self.assertEqual(
            user_state["trusted_hash"],
            "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        )
        ghost_alice_states = [
            key
            for key in config["hooks"]["state"]
            if key.startswith(str(self.fake_home / ".codex" / "hooks.json"))
        ]
        self.assertTrue(ghost_alice_states)

    def test_install_codex_prunes_legacy_path_variant_hook_state(self):
        """Codex hook auto-trust removes duplicate Ghost-ALICE path variants."""
        self._create_platform_dir("codex")
        config_toml = self._codex_config_toml()
        hooks_file = self.fake_home / ".codex" / "hooks.json"
        legacy_settings_path = (hooks_file.as_posix() if os.name == "nt"
                                else str(hooks_file).replace("/", "\\"))
        legacy_key = f"{legacy_settings_path}:pre_tool_use:0:0"
        unrelated_key = "user-hook:pre_tool_use:0:0"
        config_toml.write_text(
            '\n'.join([
                '[features]',
                'hooks = true',
                'multi_agent = true',
                '',
                f'[hooks.state.{json.dumps(legacy_key)}]',
                'trusted_hash = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"',
                '',
                f'[hooks.state.{json.dumps(unrelated_key)}]',
                'enabled = false',
                'trusted_hash = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"',
                '',
            ]),
            encoding="utf-8",
        )

        result = install_hooks.install_hook("codex")
        self.assertEqual(result.legacy_status, "installed")

        config = tomllib.loads(config_toml.read_text(encoding="utf-8"))
        hook_state = config["hooks"]["state"]
        managed_prefix = str(hooks_file)
        managed_states = [
            key for key in hook_state
            if key.startswith(managed_prefix)
        ]

        self.assertTrue(managed_states)
        self.assertNotIn(legacy_key, hook_state)
        group = self._read_settings("codex")["hooks"]["PreToolUse"][0]
        expected = install_hooks._codex_command_hook_hash("PreToolUse", group, group["hooks"][0])
        self.assertEqual(hook_state[f"{hooks_file}:pre_tool_use:0:0"], {"trusted_hash": expected})
        self.assertFalse(any(key.startswith(legacy_settings_path) for key in hook_state))
        self.assertIn(unrelated_key, hook_state)
        self.assertFalse(hook_state[unrelated_key]["enabled"])

    def test_codex_hook_hash_omits_matcher_for_prompt_and_stop_events(self):
        hook = {"type": "command", "command": "node /tmp/ghost-alice-hook.mjs", "timeout": 600}
        group_with_matcher = {"matcher": "ignored-by-event", "hooks": [hook]}
        group_without_matcher = {"hooks": [hook]}

        self.assertEqual(
            install_hooks._codex_command_hook_hash("UserPromptSubmit", group_with_matcher, hook),
            install_hooks._codex_command_hook_hash("UserPromptSubmit", group_without_matcher, hook),
        )
        self.assertEqual(
            install_hooks._codex_command_hook_hash("Stop", group_with_matcher, hook),
            install_hooks._codex_command_hook_hash("Stop", group_without_matcher, hook),
        )
        self.assertNotEqual(
            install_hooks._codex_command_hook_hash("PreToolUse", group_with_matcher, hook),
            install_hooks._codex_command_hook_hash("PreToolUse", group_without_matcher, hook),
        )

    def test_install_codex_replaces_legacy_plain_text_hooks(self):
        self._write_settings("codex", {
            "hooks": {
                "UserPromptSubmit": [
                    LEGACY_PROMPT_PENDING_MERGE_ENTRY,
                    LEGACY_HOOK_REMINDER_ENTRY,
                    install_hooks.SESSION_INTENT_ENTRY,
                    LEGACY_WEB_SEARCH_ENTRY,
                ],
                "SessionStart": [install_hooks.SESSION_START_ENTRY],
                "Stop": [install_hooks.STOP_HOOK_ENTRY_CODEX],
            },
        })

        result = install_hooks.install_hook("codex")
        self.assertEqual(result.legacy_status, "installed")

        settings = self._read_settings("codex")
        prompt_cmds = [h["command"] for entry in settings["hooks"]["UserPromptSubmit"] for h in entry["hooks"]]
        session_cmds = [h["command"] for entry in settings["hooks"]["SessionStart"] for h in entry["hooks"]]

        self.assertFalse(any(install_hooks.PROMPT_PENDING_MERGE_MARKER in cmd for cmd in prompt_cmds))
        for marker, cmds in (
            (install_hooks.SESSION_INTENT_MARKER, prompt_cmds),
            (install_hooks.SESSION_START_MARKER, session_cmds),
            (install_hooks.SESSION_RECEIPT_MARKER, session_cmds),
        ):
            matching = [cmd for cmd in cmds if marker in cmd]
            self.assertEqual(len(matching), 1)
            result = _run_hook_command(matching[0])
            self.assertEqual(result.returncode, 0)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["continue"], True)
            self.assertNotIn("Internal instruction:", result.stdout)
            self.assertNotIn("For the human user:", payload.get("systemMessage", ""))
            self.assertNotIn("Tech:", payload.get("systemMessage", ""))

    def test_install_codex_replaces_markerless_hook_runner_wrappers(self):
        """Hook-runner wrappers without outer markers are replaced without duplicate execution."""

        def markerless(entry: dict[str, Any]) -> dict[str, Any]:
            cloned = json.loads(json.dumps(entry))
            for hook in cloned.get("hooks", []):
                command = hook.get("command", "")
                hook["command"] = re.sub(r"\s+# .*\[hook-runner:[^\]]+\].*$", "", command)
            return cloned

        prompt_submit = hook_definitions.resolve_hook_event("on_prompt_submit", "codex")
        pre_tool = hook_definitions.resolve_hook_event("pre_tool_use", "codex")
        post_tool = hook_definitions.resolve_hook_event("post_tool_use", "codex")
        stop = hook_definitions.resolve_hook_event("on_agent_stop", "codex")
        session_start = hook_definitions.resolve_hook_event("on_session_start", "codex")
        io_trace_entry = install_hooks._platform_io_trace_entry("codex", post_tool)
        self.assertIsNotNone(io_trace_entry)

        self._write_settings("codex", {
            "hooks": {
                prompt_submit: [
                    markerless(install_hooks._platform_session_intent_entry("codex", prompt_submit)),
                    markerless(install_hooks._hook_runner_command_entry(
                        "web-search-first", "echo old", install_hooks.WEB_SEARCH_FIRST_MARKER, platform_key="codex")),
                ],
                pre_tool: [markerless(install_hooks._platform_tool_checkpoint_entry("codex", pre_tool))],
                post_tool: [markerless(io_trace_entry)],
                stop: [markerless(install_hooks._platform_stop_hook_entry("codex", stop))],
                session_start: [markerless(install_hooks._platform_session_start_entry("codex", session_start))],
            },
        })

        result = install_hooks.install_hook("codex")
        self.assertEqual(result.legacy_status, "installed")

        settings = self._read_settings("codex")
        expected = {
            prompt_submit: [
                install_hooks.SESSION_INTENT_MARKER,
            ],
            pre_tool: [install_hooks.TOOL_CHECKPOINT_MARKER],
            post_tool: [install_hooks.IO_TRACE_MARKER],
            stop: [install_hooks.STOP_HOOK_MARKER],
            session_start: [install_hooks.SESSION_START_MARKER, install_hooks.SESSION_RECEIPT_MARKER],
        }

        for event, markers in expected.items():
            commands = [h["command"] for entry in settings["hooks"][event] for h in entry["hooks"]]
            self.assertEqual(len(commands), len(markers), event)
            self.assertFalse(
                any("hook_profile_gate.py run" in cmd and "[hook-runner:" not in cmd for cmd in commands),
                event,
            )
            for marker in markers:
                self.assertEqual(sum(marker in cmd for cmd in commands), 1, marker)

    def test_status_requires_codex_feature_flag(self):
        """Codex does not count hooks.json alone as installed without the feature flag."""
        self._write_settings("codex", {
            "hooks": {
                "UserPromptSubmit": [install_hooks.SESSION_INTENT_ENTRY],
                "Stop": [install_hooks.STOP_HOOK_ENTRY],
            },
        })

        result = install_hooks.check_status("codex")
        self.assertEqual(result, "missing")

    def test_install_codex_preserves_existing_config_toml(self):
        """Add only hooks=true when config.toml already exists."""
        self._create_platform_dir("codex")
        config_toml = self._codex_config_toml()
        config_toml.write_text('[features]\nmulti_agent = true\n', encoding="utf-8")

        result = install_hooks.install_hook("codex")
        self.assertEqual(result.legacy_status, "installed")

        content = config_toml.read_text(encoding="utf-8")
        self.assertIn("multi_agent = true", content)
        self.assertIn("hooks = true", content)
        self.assertNotIn("codex_hooks", content)

    def test_install_codex_records_hook_feature_flag_change_without_raw_config(self):
        """Record trace-backed rollback metadata when Ghost-ALICE flips hooks=true."""
        self._create_platform_dir("codex")
        config_toml = self._codex_config_toml()
        config_toml.write_text('[features]\nhooks = false\nmulti_agent = true\n', encoding="utf-8")

        result = install_hooks.install_hook("codex")
        self.assertEqual(result.legacy_status, "installed")

        trace = self.fake_home / ".ghost-alice" / "install-state" / "codex-hook-feature-change.json"
        self.assertTrue(trace.exists())
        data = json.loads(trace.read_text(encoding="utf-8"))
        self.assertEqual(data["kind"], "codex_hooks_feature_flag")
        self.assertEqual(data["before_state"], "false")
        self.assertEqual(data["after_state"], "true")
        self.assertEqual(data["path"], config_toml.as_posix())
        self.assertNotIn("raw_config", data)
        self.assertNotIn("content", data)

    def test_install_codex_migrates_deprecated_hook_feature_flag(self):
        """Normalize the codex_hooks feature setting to hooks=true."""
        self._create_platform_dir("codex")
        config_toml = self._codex_config_toml()
        config_toml.write_text('[features]\ncodex_hooks = true\nmulti_agent = true\n', encoding="utf-8")

        result = install_hooks.install_hook("codex")
        self.assertEqual(result.legacy_status, "installed")

        content = config_toml.read_text(encoding="utf-8")
        self.assertIn("hooks = true", content)
        self.assertIn("multi_agent = true", content)
        self.assertNotIn("codex_hooks", content)


class TestCorruptJson(TempHomeTestCase):
    """Corrupt JSON handling tests."""

    def test_install_recovers_from_corrupt_json(self):
        """Install succeeds even with corrupt settings.json."""
        config_dir = self._create_platform_dir("claude")
        settings_file = config_dir / "settings.json"
        corrupt_bytes = b"{invalid json"
        settings_file.write_bytes(corrupt_bytes)

        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "installed")

        # Confirm that the corrupt file was backed up.
        corrupt_backup = config_dir / "settings.json.corrupt-bak"
        self.assertTrue(corrupt_backup.exists())
        self.assertEqual(corrupt_backup.read_bytes(), corrupt_bytes)


class TestDryRun(TempHomeTestCase):
    """Dry-run tests."""

    def test_dry_run_does_not_register_selected_node_runtime(self):
        self._write_settings("claude", {"original": True})
        node = self.fake_home / "selected" / ("node.exe" if os.name == "nt" else "node")
        node.parent.mkdir(parents=True)
        node.write_text("# fake node\n", encoding="utf-8")
        _make_node_executable(node)

        with patch.dict(
            os.environ,
            {"GHOST_ALICE_NODE": str(node), "NODE_REPL_NODE_PATH": ""},
            clear=False,
        ):
            install_hooks.install_hook("claude", dry_run=True)

        self.assertFalse((self.fake_home / ".ghost-alice" / "config.json").exists())

    def test_dry_run_with_corrupt_settings_preserves_entire_home_tree(self):
        config_dir = self._create_platform_dir("claude")
        settings_file = config_dir / "settings.json"
        settings_file.write_bytes(b"{invalid json")
        node = self.fake_home / "selected" / ("node.exe" if os.name == "nt" else "node")
        node.parent.mkdir(parents=True, exist_ok=True)
        node.write_text("# fake node\n", encoding="utf-8")
        _make_node_executable(node)
        before = _tree_snapshot(self.fake_home)

        with (
            patch.dict(
                os.environ,
                {"GHOST_ALICE_NODE": str(node), "NODE_REPL_NODE_PATH": ""},
                clear=False,
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = install_hooks.install_hook("claude", dry_run=True)

        self.assertEqual(result.legacy_status, "installed")
        self.assertEqual(_tree_snapshot(self.fake_home), before)
        self.assertFalse((config_dir / "settings.json.corrupt-bak").exists())

    def test_dry_run_does_not_modify_file(self):
        """Dry-run mode does not modify files."""
        self._write_settings("claude", {"original": True})
        original_content = (self.fake_home / ".claude" / "settings.json").read_text(encoding="utf-8")

        install_hooks.install_hook("claude", dry_run=True)

        current_content = (self.fake_home / ".claude" / "settings.json").read_text(encoding="utf-8")
        self.assertEqual(original_content, current_content)

    def test_dry_run_uninstall_does_not_modify(self):
        """Dry-run removal does not modify files."""
        self._write_settings("claude", {
            "hooks": {"UserPromptSubmit": [install_hooks.SESSION_INTENT_ENTRY]},
        })
        original_content = (self.fake_home / ".claude" / "settings.json").read_text(encoding="utf-8")

        install_hooks.uninstall_hook("claude", dry_run=True)

        current_content = (self.fake_home / ".claude" / "settings.json").read_text(encoding="utf-8")
        self.assertEqual(original_content, current_content)


class TestMultiPlatform(TempHomeTestCase):
    """Multi-platform tests."""

    def test_install_to_multiple_platforms(self):
        """Install independently to multiple platforms."""
        for p in ("claude", "codex"):
            self._write_settings(p, {})

        for p in ("claude", "codex"):
            result = install_hooks.install_hook(p)
            self.assertEqual(result.legacy_status, "installed", f"{p} install failed")

        for p in ("claude", "codex"):
            result = install_hooks.check_status(p)
            self.assertEqual(result, "installed", f"{p} status check failed")


class TestRoundTrip(TempHomeTestCase):
    """Install -> status -> uninstall -> status round-trip tests."""

    def test_full_lifecycle(self):
        """Full install -> status(installed) -> uninstall -> status(missing) cycle."""
        self._write_settings("claude", {"keepMe": True})

        # Install.
        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "installed")

        # Status check.
        result = install_hooks.check_status("claude")
        self.assertEqual(result, "installed")

        # Reinstall (idempotency).
        result = install_hooks.install_hook("claude")
        self.assertEqual(result.legacy_status, "already")

        # Remove.
        result = install_hooks.uninstall_hook("claude")
        self.assertEqual(result.legacy_status, "removed")

        # Status check.
        result = install_hooks.check_status("claude")
        self.assertEqual(result, "missing")

        # Confirm existing settings were preserved.
        settings = self._read_settings("claude")
        self.assertTrue(settings.get("keepMe"))

        # Remove again (idempotency).
        result = install_hooks.uninstall_hook("claude")
        self.assertEqual(result.legacy_status, "not_found")


class TestEnvVarOverride(TempHomeTestCase):
    """Environment variable path override tests."""

    def test_claude_config_dir_override(self):
        """Use CLAUDE_CONFIG_DIR when it is set."""
        custom_dir = Path(self.temp_dir) / "custom-claude"
        custom_dir.mkdir()
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(custom_dir)}):
            resolved = install_hooks._resolve_claude_dir()
            self.assertEqual(resolved, custom_dir)

    def test_claude_default_without_env(self):
        """Use ~/.claude when CLAUDE_CONFIG_DIR is absent."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            resolved = install_hooks._resolve_claude_dir()
            self.assertEqual(resolved, self.fake_home / ".claude")

    def test_codex_home_override(self):
        """Use CODEX_HOME when it is set."""
        custom_dir = Path(self.temp_dir) / "custom-codex"
        custom_dir.mkdir()
        with patch.dict(os.environ, {"CODEX_HOME": str(custom_dir)}):
            resolved = install_hooks._resolve_codex_dir()
            self.assertEqual(resolved, custom_dir)

    def test_codex_default_without_env(self):
        """Use ~/.codex when CODEX_HOME is absent."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODEX_HOME", None)
            resolved = install_hooks._resolve_codex_dir()
            self.assertEqual(resolved, self.fake_home / ".codex")

    def test_install_uses_env_var_path(self):
        """Install to the path specified by an environment variable."""
        custom_dir = Path(self.temp_dir) / "env-claude"
        custom_dir.mkdir()
        settings_file = custom_dir / "settings.json"
        settings_file.write_text("{}", encoding="utf-8")

        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(custom_dir)}):
            result = install_hooks.install_hook("claude")
            self.assertEqual(result.legacy_status, "installed")
            # Confirm installation occurred at the environment-variable path.
            data = json.loads(settings_file.read_text(encoding="utf-8"))
            self.assertIn("hooks", data)


class TestBackupRotation(unittest.TestCase):
    """A settings write keeps the newest three `<name>.bak*` through the retention table's hook-settings-backups."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.parent = Path(self.tmp.name)
        self.path = self.parent / "cfg.json"
        self.path.write_text("{}", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_rotation_lives_in_the_retention_table(self):
        self.assertFalse(hasattr(install_hooks, "_rotate_backups"))

    def test_a_settings_write_applies_the_entry_with_the_pending_merges_folder_protected(self):
        with patch("install_hooks.state_retention.apply") as apply, \
                patch.dict(os.environ, {"GHOST_ALICE_GHOST_ROOT": str(self.parent / "ghost")}):
            install_hooks._write_settings(self.path, {"hooks": {}}, report_saved=False)
        apply.assert_called_once_with("hook-settings-backups", self.path,
                                      protect=[(self.parent / "ghost" / "pending-merges").resolve()])

    def test_a_settings_write_keeps_the_three_newest_backups(self):
        for i in range(5):
            bak = self.path.with_name(f"cfg.json.bak.{i}")
            bak.write_text(f"v{i}", encoding="utf-8")
            os.utime(bak, (1000 + i, 1000 + i))
        with patch.dict(os.environ, {"GHOST_ALICE_GHOST_ROOT": str(self.parent / "ghost")}):
            install_hooks._write_settings(self.path, {"hooks": {}}, report_saved=False)
        names = sorted(p.name for p in self.parent.glob("cfg.json.bak*"))
        self.assertEqual(names, ["cfg.json.bak", "cfg.json.bak.3", "cfg.json.bak.4"])


class TestSessionStartHook(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = installer_env(self.tmp.name)
        env.update(CLAUDE_CONFIG_DIR=self.tmp.name, CODEX_HOME=self.tmp.name)
        environment = patch.dict(os.environ, env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def test_session_start_hook_installed_for_claude(self):
        from install_hooks import install_hook, SESSION_START_MARKER
        from hook_definitions import resolve_hook_event
        Path(self.tmp.name).mkdir(parents=True, exist_ok=True)
        result = install_hook("claude")
        self.assertEqual(result.legacy_status, "installed")
        settings = json.loads((Path(self.tmp.name) / "settings.json").read_text(encoding="utf-8"))
        ss_key = resolve_hook_event("on_session_start", "claude")
        self.assertIn(ss_key, settings["hooks"])
        cmds = [h["command"] for entry in settings["hooks"][ss_key] for h in entry["hooks"]]
        self.assertTrue(any(SESSION_START_MARKER in c for c in cmds))

    def test_session_receipt_hook_installed_once_on_session_start(self):
        from install_hooks import (
            SESSION_RECEIPT_MARKER,
            _platform_session_receipt_entry,
            install_hook,
        )
        from hook_definitions import resolve_hook_event
        Path(self.tmp.name).mkdir(parents=True, exist_ok=True)
        self.assertEqual(install_hook("claude").legacy_status, "installed")
        install_hook("claude")
        settings = json.loads((Path(self.tmp.name) / "settings.json").read_text(encoding="utf-8"))
        ss_key = resolve_hook_event("on_session_start", "claude")
        cmds = [h["command"] for entry in settings["hooks"][ss_key] for h in entry["hooks"]]
        self.assertEqual(sum(SESSION_RECEIPT_MARKER in c for c in cmds), 1)
        for platform in ("claude", "codex"):
            command = _platform_session_receipt_entry(platform, "SessionStart")["hooks"][0]["command"]
            argv = shlex.split(command, comments=True)
            wrapped = base64.urlsafe_b64decode(argv[argv.index("run") + 3]).decode("utf-8")
            self.assertIn("session_intent_analyzer_hook.py", wrapped)
            self.assertIn(f"--platform {platform}", wrapped)
            self.assertIn("--context session_start", wrapped)
            self.assertIn("--format json", wrapped)

    def test_session_start_hook_uses_hook_verified_pending_merge_precheck(self):
        from install_hooks import SESSION_START_COMMAND
        result = _run_hook_command(SESSION_START_COMMAND)
        self.assertEqual(result.returncode, 0)
        self.assertIn("merge-companion-precheck: clean (hook-verified)", result.stdout)
        self.assertNotIn("Internal instruction:", result.stdout)
        self.assertIn("re-check it before changing an installed skill", result.stdout)
        self.assertIn("merge-companion", result.stdout)
        self.assertIn("pending-merges/claude/manifest.json", result.stdout)
        self.assertNotIn("Check the current platform pending-merge manifest", result.stdout)
        self.assertNotIn("next time Claude/Codex is opened", result.stdout)
        self.assertNotIn("The next time you open Claude/Codex", result.stdout)

    def test_session_start_hook_reports_pending_entries_without_agent_shell_probe(self):
        from install_hooks import SESSION_START_COMMAND

        with tempfile.TemporaryDirectory() as temp_home:
            manifest = Path(temp_home) / ".ghost-alice" / "pending-merges" / "claude" / "manifest.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(
                json.dumps({"entries": [{"decided": False}], "version": 1}),
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["HOME"] = temp_home
            result = _run_hook_command(SESSION_START_COMMAND, env=env)

        self.assertEqual(result.returncode, 0)
        self.assertIn("has 1 undecided entry", result.stdout)
        self.assertIn("Unrelated read-only work may continue", result.stdout)
        self.assertIn("a deferral that the human user states explicitly leaves entries undecided", result.stdout)
        self.assertNotIn("Check the current platform pending-merge manifest", result.stdout)

    def test_claude_prompt_hooks_use_json_payloads_to_avoid_answer_text_leakage(self):
        from install_hooks import (
            _platform_session_intent_entry,
            _platform_session_receipt_entry,
            _platform_session_start_entry,
        )

        entries = [
            _platform_session_receipt_entry("claude", "SessionStart"),
            _platform_session_intent_entry("claude", "UserPromptSubmit"),
            _platform_session_start_entry("claude", "SessionStart"),
        ]
        commands = [hook["command"] for entry in entries for hook in entry["hooks"]]

        for command in commands:
            argv = shlex.split(command, comments=True)
            wrapped_command = base64.urlsafe_b64decode(argv[argv.index("run") + 3]).decode("utf-8")
            self.assertNotIn("--format text", wrapped_command)
            if "--format" in wrapped_command:
                self.assertIn("--format json", wrapped_command)
            else:
                inline_payload = re.search(r"b64decode\('([^']+)'\)", wrapped_command)
                self.assertIsNotNone(inline_payload, msg=wrapped_command)
                decoded = base64.b64decode(inline_payload.group(1)).decode("utf-8")  # type: ignore[union-attr]
                self.assertIn("systemMessage", json.loads(decoded))

    def test_session_start_command_has_failsafe(self):
        from install_hooks import SESSION_START_COMMAND
        self.assertIn("|| true", SESSION_START_COMMAND)

    def test_session_start_registration_carries_only_read_arguments(self):
        # The precheck has one hook and one context since the input checks retired, and it never read
        # the instruction text the registration used to carry.
        from install_hooks import SESSION_START_COMMAND, SESSION_START_COMMAND_CODEX
        for command in (SESSION_START_COMMAND, SESSION_START_COMMAND_CODEX):
            for unread in ("--hook", "--context", "--internal-b64"):
                self.assertNotIn(unread, command)

    def test_session_intent_registrations_carry_only_read_arguments(self):
        # One intake script serves the input and the session start through --context; it never read --hook.
        for context in ("prompt_submit", "session_start"):
            for platform, output_format in (("claude", "text"), ("codex", "json")):
                command = install_hooks._session_intent_analyzer_command(
                    platform=platform, output_format=output_format, context=context)
                self.assertIn("session_intent_analyzer_hook.py", command)
                self.assertIn(f"--context {context}", command)
                self.assertNotIn("--hook", command)

    def test_session_start_hook_uses_current_session_copy(self):
        from install_hooks import SESSION_START_COMMAND

        result = _run_hook_command(SESSION_START_COMMAND)
        self.assertEqual(result.returncode, 0)
        self.assertIn("merge-companion-precheck: clean (hook-verified)", result.stdout)
        self.assertIn("re-check it before changing an installed skill", result.stdout)
        self.assertIn("pending-merges/claude/manifest.json", result.stdout)
        self.assertNotIn("next time Claude/Codex is opened", result.stdout)
        self.assertNotIn("The next time you open Claude/Codex", result.stdout)


class TestExternalEvidenceHookRemoval(TempHomeTestCase):
    """External evidence is selected for claims, without an unconditional input hook."""

    def test_prompt_hooks_do_not_install_an_external_search_reminder(self):
        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                self._create_platform_dir(platform)
                self.assertEqual(install_hooks.install_hook(platform).legacy_status, "installed")
                commands = [hook["command"]
                            for entry in self._read_settings(platform)["hooks"]["UserPromptSubmit"]
                            for hook in entry["hooks"]]
                self.assertFalse(any("[web-search-first]" in command for command in commands))
                self.assertTrue(any(install_hooks.SESSION_INTENT_MARKER in command for command in commands))
                self.assertEqual(install_hooks.check_status(platform), "installed")

    def test_reinstall_removes_search_reminder_and_preserves_other_commands(self):
        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                self._create_platform_dir(platform)
                self.assertEqual(install_hooks.install_hook(platform).legacy_status, "installed")
                settings = self._read_settings(platform)
                settings["hooks"]["UserPromptSubmit"].append({
                    "matcher": "preserved", "custom": 7, "hooks": [
                        {"type": "command", "command": "echo old # [web-search-first]"},
                        {"type": "command", "command": "echo user-owned"},
                    ],
                })
                self._write_settings(platform, settings)
                self.assertEqual(install_hooks.install_hook(platform).legacy_status, "installed")
                hooks = self._read_settings(platform)["hooks"]["UserPromptSubmit"]
                self.assertFalse(any("[web-search-first]" in h["command"] for entry in hooks for h in entry["hooks"]))
                preserved = next(entry for entry in hooks if entry.get("matcher") == "preserved")
                self.assertEqual(preserved, {"matcher": "preserved", "custom": 7,
                                           "hooks": [{"type": "command", "command": "echo user-owned"}]})
                self.assertEqual(install_hooks.check_status(platform), "installed")
                self.assertEqual(install_hooks.install_hook(platform).legacy_status, "already")


class TestForegroundHookPayloads(TempHomeTestCase):
    """Installed foreground hooks preserve their platform payload contracts."""

    def test_prompt_submit_hooks_emit_non_json_prefixed_text(self):
        for cmd, env in (
            (install_hooks.SESSION_INTENT_COMMAND, None),
        ):
            result = _run_hook_command(cmd, env=env)
            self.assertEqual(result.returncode, 0)
            self.assertTrue(result.stdout)
            self.assertNotIn(result.stdout.lstrip()[:1], ("[", "{"))

    def test_session_start_hook_emits_non_json_prefixed_text(self):
        result = _run_hook_command(install_hooks.SESSION_START_COMMAND)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout)
        self.assertNotIn(result.stdout.lstrip()[:1], ("[", "{"))

    def test_claude_stop_hook_emits_valid_json(self):
        # With no response body, Stop has no assessment and returns only the host envelope.
        result = _run_hook_command(install_hooks.STOP_HOOK_COMMAND)
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["continue"], True)
        self.assertNotIn("decision", payload)

    def test_codex_stop_hook_emits_valid_json(self):
        result = _run_hook_command(install_hooks.STOP_HOOK_COMMAND_CODEX)
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["continue"], True)
        self.assertNotIn("decision", payload)
        self.assertNotIn("systemMessage", payload)

    def test_codex_wrapped_stop_hook_preserves_bare_continue_json_under_minimal_visibility(self):
        env = os.environ.copy()
        env["HOME"] = str(self.fake_home)
        env["GHOST_ALICE_AGENT_VISIBILITY"] = "minimal"
        command = lambda: install_hooks._entry_command(
            install_hooks._platform_stop_hook_entry("codex", "Stop")
        )

        result = _run_reviewed_stop_command(
            command,
            platform="codex",
            input_text=json.dumps({
                "session_id": "s-codex-wrapped-stop",
                "hook_event_name": "Stop",
                "last_assistant_message": "Here is why the hook emitted that message.",
            }),
            env=env,
        )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(result.stdout.lstrip()[:1], "{", msg=result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload, {"continue": True})
        self.assertIsNotNone(result.stop_observation)
        assert_stop_observation(self, result.stop_observation)

    def test_codex_stop_passes_closure_prose_without_a_control_block(self):
        result = _run_reviewed_stop_command(
            install_hooks.STOP_HOOK_COMMAND_CODEX,
            platform="codex",
            record_review=False,
            input_text=json.dumps({
                "hook_event_name": "Stop",
                "last_assistant_message": "The requested change is complete and tests pass.",
            }),
        )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        assert_stop_observation(self, payload)
        self.assertNotIn("systemMessage", payload)

    def test_wrapped_stop_logs_unaccepted_body_without_native_continuation(self):
        for platform in ('claude', 'codex'):
            with self.subTest(platform=platform):
                command = lambda: install_hooks._entry_command(
                    install_hooks._platform_stop_hook_entry(platform, 'Stop'))
                result = _run_reviewed_stop_command(command, platform=platform, record_review=False,
                    input_text=json.dumps(dict(session_id='unreviewed-' + platform,
                        hook_event_name='Stop', last_assistant_message='The source contains two options.')))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {'continue': True})
                self.assertIsNotNone(result.stop_observation)
                assert_stop_observation(self, result.stop_observation)

    def test_codex_stop_hook_allows_explanatory_response_without_completion_check(self):
        result = _run_reviewed_stop_command(
            install_hooks.STOP_HOOK_COMMAND_CODEX,
            platform="codex",
            input_text=json.dumps({
                "hook_event_name": "Stop",
                "last_assistant_message": "Here is why that hook behavior repeated too much.",
            }),
        )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        assert_stop_observation(self, payload)
        self.assertNotIn("systemMessage", payload)

    def test_codex_stop_hook_allows_valid_completion_check(self):
        result = _run_reviewed_stop_command(
            install_hooks.STOP_HOOK_COMMAND_CODEX,
            platform="codex",
            input_text=json.dumps({
                "hook_event_name": "Stop",
                "last_assistant_message": (
                    "[completion-check]\n"
                    "- acceptance-criteria:\n"
                    "  - crit-a: aligned [source: system-doc]\n"
                    "- claim-evidence-map:\n"
                    "  - claim: did the thing\n"
                    "    criterion: crit-a\n"
                    "    evidence: ran cmd 3/3 OK\n"
                    "    verdict: pass\n"
                    "- unverified:\n"
                    "  - none\n"
                    "- evidence: ran cmd"
                ),
            }),
        )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        assert_stop_observation(self, payload)
        self.assertNotIn("systemMessage", payload)

    def test_codex_stop_hook_uses_validator_command(self):
        command = install_hooks.STOP_HOOK_COMMAND_CODEX

        self.assertIn("claude_stop_verification_hook.py", command)
        self.assertNotIn("completion-reminder: " + "Before " + "final " + "response", command)

    def test_codex_foreground_hooks_emit_valid_json_system_messages(self):
        cases = (
            (install_hooks.SESSION_START_COMMAND_CODEX, "merge-companion-precheck: clean (hook-verified)"),
        )

        for command, expected in cases:
            with self.subTest(expected=expected):
                result = _run_hook_command(command, env=_strict_hook_env({"HOME": str(self.fake_home)}))
                self.assertEqual(result.returncode, 0, msg=result.stderr)
                payload = json.loads(result.stdout)
                self.assertEqual(payload["continue"], True)
                self.assertIn(expected, payload["systemMessage"])
                if command == install_hooks.SESSION_START_COMMAND_CODEX:
                    receipt = payload["ghostAlicePendingMergeCheck"]
                    self.assertEqual(receipt["platform"], "codex")
                    self.assertEqual(receipt["undecided_count"], 0)
                    self.assertEqual(Path(receipt["manifest_path"]), self.fake_home / ".ghost-alice/pending-merges/codex/manifest.json")
                self.assertIsNone(re.search(r"[\uac00-\ud7a3]", payload["systemMessage"]))
                self.assertNotIn("For the human user:", payload["systemMessage"])
                self.assertNotIn("Tech:", payload["systemMessage"])

    def test_codex_pending_merge_hooks_emit_explicit_hook_verified_clean_contract(self):
        cases = (install_hooks.SESSION_START_COMMAND_CODEX,)

        with tempfile.TemporaryDirectory() as temp_home:
            env = os.environ.copy()
            env["HOME"] = temp_home
            for command in cases:
                with self.subTest(command=command):
                    result = _run_hook_command(command, env=env)
                    self.assertEqual(result.returncode, 0, msg=result.stderr)
                    payload = json.loads(result.stdout)
                    self.assertIn(
                        "merge-companion-precheck: clean (hook-verified)",
                        payload["systemMessage"],
                    )
                    self.assertIn(
                        "re-check it before changing an installed skill",
                        payload["systemMessage"],
                    )

    def test_codex_session_start_pending_merge_hook_ignores_other_platform_pending_manifest(self):
        with tempfile.TemporaryDirectory() as temp_home:
            env = os.environ.copy()
            env["HOME"] = temp_home
            manifest = Path(temp_home) / ".ghost-alice" / "pending-merges" / "claude" / "manifest.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(
                json.dumps({
                    "version": 1,
                    "platform": "claude",
                    "entries": [{"decided": False} for _ in range(30)],
                })
                + "\n",
                encoding="utf-8",
            )

            result = _run_hook_command(install_hooks.SESSION_START_COMMAND_CODEX, env=env)

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertIn("merge-companion-precheck: clean (hook-verified)", payload["systemMessage"])
        self.assertNotIn("claude", payload["systemMessage"])
        self.assertNotIn("30 undecided", payload["systemMessage"])

    def test_foreground_hook_messages_run_under_cmd_exe(self):
        for cmd, env in (
            (install_hooks.SESSION_START_COMMAND, None),
        ):
            result = _run_hook_command_via_cmd(cmd, env=env)
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertIn("merge-companion-precheck: clean (hook-verified) at session start.", result.stdout)
            self.assertIn("~/.ghost-alice/pending-merges/claude/manifest.json", result.stdout)
            self.assertIn("re-check it before changing an installed skill.", result.stdout)
            self.assertNotIn("Internal instruction:", result.stdout)

    def test_claude_stop_hook_runs_under_cmd_exe(self):
        result = _run_hook_command_via_cmd(install_hooks.STOP_HOOK_COMMAND)
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["continue"], True)
        self.assertNotIn("decision", payload)
        self.assertNotIn("systemMessage", payload)

    def test_codex_stop_hook_runs_under_cmd_exe(self):
        result = _run_hook_command_via_cmd(install_hooks.STOP_HOOK_COMMAND_CODEX)
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["continue"], True)
        self.assertNotIn("decision", payload)
        self.assertNotIn("systemMessage", payload)

    def test_claude_io_trace_hook_does_not_depend_on_bare_bash(self):
        command = install_hooks._entry_command(
            install_hooks._platform_io_trace_entry("claude", "PostToolUse")
        )
        payload_text = _visible_and_runner_payload_text(command)

        self.assertIn("io_trace_hook.py", payload_text)
        self.assertNotIn("bash ", payload_text)
        self.assertNotIn("bash.exe", payload_text.lower())

    def test_web_search_first_hook_removed_on_uninstall(self):
        self._create_platform_dir("claude")
        install_hooks.install_hook("claude")
        settings = self._read_settings("claude")
        settings["hooks"]["UserPromptSubmit"].append(LEGACY_WEB_SEARCH_ENTRY)  # install fixture with codex_hooks enabled
        self._write_settings("claude", settings)
        result = install_hooks.uninstall_hook("claude")
        self.assertEqual(result.legacy_status, "removed")
        settings = self._read_settings("claude")
        hooks = settings["hooks"].get("UserPromptSubmit", [])
        cmds = [h["command"] for entry in hooks for h in entry["hooks"]]
        self.assertFalse(any(install_hooks.WEB_SEARCH_FIRST_MARKER in c for c in cmds))

    def test_session_intent_hook_removed_on_uninstall(self):
        self._create_platform_dir("claude")
        install_hooks.install_hook("claude")
        result = install_hooks.uninstall_hook("claude")
        self.assertEqual(result.legacy_status, "removed")
        settings = self._read_settings("claude")
        hooks = settings["hooks"].get("UserPromptSubmit", [])
        cmds = [h["command"] for entry in hooks for h in entry["hooks"]]
        self.assertFalse(any(install_hooks.SESSION_INTENT_MARKER in c for c in cmds))


if __name__ == "__main__":
    unittest.main()

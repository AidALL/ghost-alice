#!/usr/bin/env python3
"""Tests for binding validation, zero-regex identity/log helpers, and isolated -I entrypoints."""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

SHARED = Path(__file__).resolve().parent
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

from symlink_testing import fixture_symlink  # noqa: E402


def _imported_module_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
    return found


class ZeroRegexAndLayerImportTests(unittest.TestCase):
    def test_owned_core_modules_do_not_import_re(self):
        for filename in ("binding_validation.py", "session_identity.py", "strict_session_log.py"):
            path = SHARED / filename
            with self.subTest(module=filename):
                self.assertTrue(path.is_file(), f"missing {path}")
                self.assertNotIn("re", _imported_module_names(path))

    def test_binding_validation_imports_only_stdlib_and_install_destination(self):
        path = SHARED / "binding_validation.py"
        self.assertTrue(path.is_file(), f"missing {path}")
        non_stdlib = _imported_module_names(path) - set(sys.stdlib_module_names) - {"__future__"}
        self.assertLessEqual(non_stdlib, {"install_destination"})

    def test_session_identity_imports_only_stdlib(self):
        path = SHARED / "session_identity.py"
        non_stdlib = _imported_module_names(path) - set(sys.stdlib_module_names) - {"__future__"}
        self.assertEqual(non_stdlib, set())


class BindingValidationPrimitiveTests(unittest.TestCase):
    def setUp(self) -> None:
        import binding_validation
        self.bv = binding_validation

    def test_is_non_bool_int(self):
        for valid in (0, 1, -1, 42, 10**12):
            with self.subTest(valid=valid):
                self.assertTrue(self.bv.is_non_bool_int(valid))
        for invalid in (True, False, 1.0, "1", None, [], {}):
            with self.subTest(invalid=invalid):
                self.assertFalse(self.bv.is_non_bool_int(invalid))

    def test_profile_id_validation_and_parsing(self):
        for valid in ("0", "1", "2", "10", "9876543210"):
            with self.subTest(valid=valid):
                self.assertTrue(self.bv.is_valid_profile_id(valid))
                self.assertEqual(self.bv.parse_profile_id(valid), valid)
        for invalid in ("", "00", "01", "007", "-1", "+1", " 1", "1 ", "١", "٢٣", "../0", "0/1", 0, 1, True, None):
            with self.subTest(invalid=invalid):
                self.assertFalse(self.bv.is_valid_profile_id(invalid))
                with self.assertRaises(ValueError):
                    self.bv.parse_profile_id(invalid)

    def test_is_sha256_hex(self):
        valid = hashlib.sha256(b"ghost-alice").hexdigest()
        self.assertTrue(self.bv.is_sha256_hex(valid))
        self.assertTrue(self.bv.is_sha256_hex("0" * 64))
        for invalid in (
            valid.upper(),
            valid[:-1],
            valid + "0",
            "g" * 64,
            "",
            None,
            123,
        ):
            with self.subTest(invalid=invalid):
                self.assertFalse(self.bv.is_sha256_hex(invalid))

    def test_is_safe_id(self):
        for valid in ("a", "z", "codex", "session-intent-1", "a0-b9"):
            with self.subTest(valid=valid):
                self.assertTrue(self.bv.is_safe_id(valid))
        for invalid in ("", "A", "Codex", "1abc", "-abc", "a_b", "a.b", "a/b", "a b", "é", None, 1):
            with self.subTest(invalid=invalid):
                self.assertFalse(self.bv.is_safe_id(invalid))

    def test_is_valid_token(self):
        for valid in ("0", "a", "Z", "token_1.2-3", uuid.uuid4().hex):
            with self.subTest(valid=valid):
                self.assertTrue(self.bv.is_valid_token(valid))
        for invalid in ("", ".lead", "-lead", "_lead", "a/b", "a b", "a:b", "é", "١", None, 123):
            with self.subTest(invalid=invalid):
                self.assertFalse(self.bv.is_valid_token(invalid))

    def test_is_canonical_uuid(self):
        sample = str(uuid.uuid4())
        self.assertTrue(self.bv.is_canonical_uuid(sample))
        for invalid in (
            sample.upper(),
            sample.replace("-", ""),
            "{" + sample + "}",
            "urn:uuid:" + sample,
            "not-a-uuid",
            "",
            None,
            uuid.uuid4(),
        ):
            with self.subTest(invalid=invalid):
                self.assertFalse(self.bv.is_canonical_uuid(invalid))

    def test_has_lone_surrogate(self):
        self.assertFalse(self.bv.has_lone_surrogate(""))
        self.assertFalse(self.bv.has_lone_surrogate("hello 한글 😀"))
        self.assertTrue(self.bv.has_lone_surrogate("bad \ud800"))
        self.assertTrue(self.bv.has_lone_surrogate("bad \udcec"))
        self.assertTrue(self.bv.has_lone_surrogate("bad \udfff"))
        with self.assertRaises(TypeError):
            self.bv.has_lone_surrogate(None)  # type: ignore[arg-type]

    def test_unique_json_object_rejects_duplicate_keys(self):
        parsed = json.loads('{"a": 1, "b": {"c": 2}}', object_pairs_hook=self.bv.unique_json_object)
        self.assertEqual(parsed, {"a": 1, "b": {"c": 2}})
        with self.assertRaisesRegex(ValueError, "Duplicate JSON key: a"):
            json.loads('{"a": 1, "a": 2}', object_pairs_hook=self.bv.unique_json_object)
        with self.assertRaisesRegex(ValueError, "Duplicate JSON key: k"):
            json.loads('{"nested": {"k": 1, "k": 2}}', object_pairs_hook=self.bv.unique_json_object)

    def test_ensure_isolated_shared_path_verifies_and_inserts_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shared_dir = root / "pkg" / "_shared"
            shared_dir.mkdir(parents=True)
            script = shared_dir / "entry.py"
            script.write_text("# stub\n", encoding="utf-8")

            fake_sys_path = ["/stdlib"]
            with mock.patch.object(sys, "path", fake_sys_path):
                resolved = self.bv.ensure_isolated_shared_path(script)
                self.assertEqual(resolved, shared_dir)
                self.assertEqual(fake_sys_path[0], str(shared_dir))
                # Calling again does not duplicate the entry.
                resolved_again = self.bv.ensure_isolated_shared_path(script)
                self.assertEqual(resolved_again, shared_dir)
                self.assertEqual(fake_sys_path.count(str(shared_dir)), 1)

            nested_script = root / "pkg" / "bin" / "adapter.py"
            nested_script.parent.mkdir(parents=True)
            nested_script.write_text("# stub\n", encoding="utf-8")
            fake_sys_path2 = ["/stdlib"]
            with mock.patch.object(sys, "path", fake_sys_path2):
                resolved_rel = self.bv.ensure_isolated_shared_path(nested_script, relative_shared="../_shared")
                self.assertEqual(resolved_rel, shared_dir)
                self.assertEqual(fake_sys_path2[0], str(shared_dir))

            with self.assertRaises(FileNotFoundError):
                self.bv.ensure_isolated_shared_path(nested_script, relative_shared="../does-not-exist")
            with self.assertRaises(ValueError):
                self.bv.ensure_isolated_shared_path(nested_script, relative_shared=str(shared_dir))


class ValidateBindingConflictsTests(unittest.TestCase):
    def setUp(self) -> None:
        import binding_validation
        self.bv = binding_validation
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name).resolve()
        self.home = self.root / "home"
        self.ghost = self.home / ".ghost-alice"
        self.ledger = self.ghost / "session-intent"
        self.other = self.root / "other"
        self.home.mkdir()
        self.other.mkdir()

    def test_ghost_root_padding_is_rejected_before_filesystem_normalization(self):
        # Windows can resolve a padded directory like the original, yet a child path
        # under that spelling need not find the installation's migration barrier.
        env = {"GHOST_ALICE_GHOST_ROOT": str(self.ghost) + " "}
        with mock.patch.object(Path, "resolve", return_value=self.ghost):
            conflicts = self.bv.validate_binding_conflicts(env, expected_ghost_root=self.ghost)
        self.assertTrue(any("GHOST_ALICE_GHOST_ROOT" in detail for detail in conflicts))

    def test_clean_matching_env_returns_no_conflicts(self):
        env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "GHOST_ALICE_GHOST_ROOT": str(self.ghost),
            "GHOST_ALICE_SESSION_INTENT_ROOT": str(self.ledger),
            "GHOST_ALICE_PLATFORM": "antigravity",
            "GHOST_ALICE_OWNED_ROOT": str(self.home),
        }
        snapshot = dict(env)
        conflicts = self.bv.validate_binding_conflicts(
            env,
            expected_ghost_root=self.ghost,
            expected_ledger_root=self.ledger,
            expected_platform="Antigravity",
            expected_home=self.home,
        )
        self.assertEqual(conflicts, [])
        self.assertEqual(env, snapshot)

    def test_empty_env_is_clean(self):
        self.assertEqual(
            self.bv.validate_binding_conflicts(
                {},
                expected_ghost_root=self.ghost,
                expected_ledger_root=self.ledger,
                expected_platform="aside",
                expected_home=self.home,
            ),
            [],
        )

    def test_detects_ghost_ledger_platform_and_home_conflicts(self):
        env = {
            "HOME": str(self.other),
            "USERPROFILE": str(self.root / "third"),
            "GHOST_ALICE_GHOST_ROOT": str(self.other / ".ghost-alice"),
            "GHOST_ALICE_SESSION_INTENT_ROOT": str(self.other / "ledger"),
            "GHOST_ALICE_PLATFORM": "codex",
        }
        conflicts = self.bv.validate_binding_conflicts(
            env,
            expected_ghost_root=self.ghost,
            expected_ledger_root=self.ledger,
            expected_platform="antigravity",
            expected_home=self.home,
        )
        joined = "\n".join(conflicts)
        self.assertIn("GHOST_ALICE_GHOST_ROOT", joined)
        self.assertIn("GHOST_ALICE_SESSION_INTENT_ROOT", joined)
        self.assertIn("GHOST_ALICE_PLATFORM", joined)
        self.assertIn("HOME", joined)
        self.assertIn("USERPROFILE", joined)

    def test_detects_home_userprofile_mismatch_even_without_expected_home(self):
        env = {"HOME": str(self.home), "USERPROFILE": str(self.other)}
        conflicts = self.bv.validate_binding_conflicts(env)
        self.assertEqual(len(conflicts), 1)
        self.assertIn("HOME", conflicts[0])
        self.assertIn("USERPROFILE", conflicts[0])

    def test_detects_owned_root_escape_and_allows_isolated_caller_home(self):
        isolated = self.root / "isolated"
        isolated.mkdir()
        iso_ghost = isolated / ".ghost-alice"
        iso_ledger = iso_ghost / "session-intent"
        # Isolated transport keeps caller HOME while confining ghost & ledger inside owned_root.
        valid_isolated_env = {
            "HOME": str(self.other),
            "GHOST_ALICE_OWNED_ROOT": str(isolated),
            "GHOST_ALICE_GHOST_ROOT": str(iso_ghost),
            "GHOST_ALICE_SESSION_INTENT_ROOT": str(iso_ledger),
        }
        self.assertEqual(
            self.bv.validate_binding_conflicts(
                valid_isolated_env,
                expected_ghost_root=iso_ghost,
                expected_ledger_root=iso_ledger,
            ),
            [],
        )

        # Escaping ghost or ledger root must be reported.
        escaping_env = {
            "GHOST_ALICE_OWNED_ROOT": str(isolated),
            "GHOST_ALICE_GHOST_ROOT": str(self.ghost),
            "GHOST_ALICE_SESSION_INTENT_ROOT": str(self.ledger),
        }
        conflicts = self.bv.validate_binding_conflicts(escaping_env)
        joined = "\n".join(conflicts)
        self.assertIn("GHOST_ALICE_OWNED_ROOT", joined)
        self.assertIn("GHOST_ALICE_GHOST_ROOT", joined)
        self.assertIn("GHOST_ALICE_SESSION_INTENT_ROOT", joined)

        # Implicit ghost root derived from HOME escaping owned_root must also be caught.
        implicit_escape = {"HOME": str(self.other), "GHOST_ALICE_OWNED_ROOT": str(isolated)}
        conflicts2 = self.bv.validate_binding_conflicts(implicit_escape)
        self.assertTrue(any("GHOST_ALICE_OWNED_ROOT" in item for item in conflicts2))

        # Expected ghost/ledger escaping owned_root when env doesn't specify them.
        conflicts3 = self.bv.validate_binding_conflicts(
            {"GHOST_ALICE_OWNED_ROOT": str(isolated)},
            expected_ghost_root=self.ghost,
            expected_ledger_root=self.ledger,
        )
        self.assertTrue(any("expected_ghost_root" in item for item in conflicts3))
        self.assertTrue(any("expected_ledger_root" in item for item in conflicts3))

    def test_symlinked_equivalent_paths_do_not_conflict(self):
        link = self.root / "home-link"
        fixture_symlink(link, self.home, target_is_directory=True)
        env = {
            "HOME": str(link),
            "USERPROFILE": str(self.home),
            "GHOST_ALICE_GHOST_ROOT": str(link / ".ghost-alice"),
        }
        self.assertEqual(
            self.bv.validate_binding_conflicts(env, expected_home=self.home, expected_ghost_root=self.ghost),
            [],
        )

    def test_homedrive_homepath_fallback_conflicts_with_expected_home(self):
        env = {"HOMEDRIVE": str(self.other), "HOMEPATH": ""}
        # Only triggers when both HOMEDRIVE and HOMEPATH are non-empty.
        self.assertEqual(self.bv.validate_binding_conflicts(env, expected_home=self.home), [])
        env2 = {"HOMEDRIVE": str(self.other), "HOMEPATH": "/sub"}
        conflicts = self.bv.validate_binding_conflicts(env2, expected_home=self.home)
        self.assertTrue(any("HOMEDRIVE/HOMEPATH" in item for item in conflicts))

    def test_rejects_relative_paths_nul_bytes_and_invalid_platform(self):
        env = {
            "GHOST_ALICE_GHOST_ROOT": "relative/ghost",
            "GHOST_ALICE_SESSION_INTENT_ROOT": "/tmp/bad\x00ledger",
            "GHOST_ALICE_OWNED_ROOT": "relative/owned",
            "GHOST_ALICE_PLATFORM": "../codex",
            "HOME": "relative/home",
        }
        conflicts = self.bv.validate_binding_conflicts(env)
        joined = "\n".join(conflicts)
        for name in (
            "GHOST_ALICE_GHOST_ROOT",
            "GHOST_ALICE_SESSION_INTENT_ROOT",
            "GHOST_ALICE_OWNED_ROOT",
            "GHOST_ALICE_PLATFORM",
            "HOME",
        ):
            self.assertIn(name, joined)


class SessionIdentityHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        import session_identity
        self.si = session_identity

    def test_payload_keys_unchanged_without_global_conversation_id(self):
        self.assertEqual(
            self.si.PAYLOAD_KEYS,
            ("session_id", "sessionId", "conversation_id", "thread_id", "threadId"),
        )
        self.assertNotIn("conversationId", self.si.PAYLOAD_KEYS)

    def test_safe_component_matches_exact_legacy_regex_semantics(self):
        cases = (
            ("a=b.c_d-e", "a=b.c_d-e"),
            (" ./x y/z. ", "x-y-z"),
            ("a   b--c", "a-b--c"),
            ("a - b", "a---b"),
            ("../s 123", "s-123"),
            ("..--..", "unknown"),
            ("", "unknown"),
            ("x" * 130, "x" * 120),
            ("한글/session", "session"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.si.safe_component(raw), expected)
        self.assertTrue(self.si.is_exact("a--b=1.2_3"))
        self.assertFalse(self.si.is_exact("a - b"))
        self.assertFalse(self.si.is_exact(".leading"))
        self.assertFalse(self.si.is_exact("trailing-"))

    def test_extra_candidates_is_keyword_only_and_host_isolated(self):
        sid = str(uuid.uuid4())
        payload = {"conversationId": sid}
        env = {"GHOST_ALICE_SESSION_ID": "env-fallback"}
        # Without extra_candidates, conversationId is ignored (no Claude/Codex bleed).
        self.assertEqual(self.si.session_candidates("claude", payload, env), ["env-fallback"])
        self.assertEqual(self.si.bound_session("codex", payload, env), "env-fallback")
        # With host-supplied extra_candidates, host candidate wins over env fallback.
        self.assertEqual(
            self.si.session_candidates("antigravity", payload, env, extra_candidates=(sid,)),
            [sid, "env-fallback"],
        )
        self.assertEqual(
            self.si.bound_session("antigravity", payload, env, extra_candidates=(sid,)),
            sid,
        )
        # Payload keys still precede extra_candidates, which precede env fallbacks.
        self.assertEqual(
            self.si.session_candidates("codex", {"session_id": "p0"}, {"CODEX_THREAD_ID": "e1"}, extra_candidates=("h1",)),
            ["p0", "h1", "e1"],
        )
        # Must be keyword-only.
        with self.assertRaises(TypeError):
            self.si.session_candidates("antigravity", payload, env, (sid,))  # type: ignore[misc]
        with self.assertRaises(TypeError):
            self.si.bound_session("antigravity", payload, env, (sid,))  # type: ignore[misc]
        # Bare string extra_candidates is rejected instead of iterating characters.
        with self.assertRaises(TypeError):
            self.si.session_candidates("antigravity", payload, env, extra_candidates=sid)


class StrictSessionLogAdapterAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        import strict_session_log
        self.ssl = strict_session_log
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.home = Path(self.temp_dir.name)
        env_patch = mock.patch.dict(os.environ, {"GHOST_ALICE_GHOST_ROOT": str(self.home / ".ghost-alice")})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_safe_component_preserves_non_equals_rule(self):
        self.assertEqual(self.ssl.safe_component("thread=1"), "thread-1")
        self.assertEqual(self.ssl.safe_component("../s 123"), "s-123")
        self.assertEqual(self.ssl.safe_component("a - b"), "a---b")
        self.assertEqual(self.ssl.safe_component("..", "fallback"), "fallback")

    def test_append_adapter_audit_writes_metadata_only_and_strips_raw_text_and_secrets(self):
        path = self.ssl.append_adapter_audit(
            home=self.home,
            platform="antigravity",
            session_id="11111111-1111-4111-8111-111111111111",
            hook_id="antigravity-intent",
            event="Stop",
            status="unresolved",
            detail_fields={
                "reason": "transcript_truncated \udcec",
                "input_event_id": "evt-001",
                "response_id": "resp-001",
                "prompt_digest": "sha256:" + "a" * 64,
                "step_index": 7,
                "fully_idle": False,
                "continuation_active": True,
                "prompt": "TOP SECRET USER PROMPT",
                "userPrompt": "ANOTHER PROMPT",
                "raw_input": "RAW INPUT TEXT",
                "reply": "SECRET ASSISTANT REPLY",
                "last_assistant_message": "FULL ASSISTANT MESSAGE",
                "content": "BODY CONTENT",
                "stdin": "RAW STDIN",
                "stdout": "RAW STDOUT",
                "stderr": "RAW STDERR",
                "api_key": "sk-secret-key",
                "access_token": "tok-secret",
                "authorization": "Bearer secret-bearer",
                "cookie": "session=secret",
                "password": "hunter2",
                "nested": {
                    "safe_code": "incomplete",
                    "secret": "nested-secret",
                    "reply_text": "nested-reply",
                },
            },
        )
        self.assertTrue(path.is_file())
        raw_text = path.read_text(encoding="utf-8")
        for forbidden_value in (
            "TOP SECRET USER PROMPT",
            "ANOTHER PROMPT",
            "RAW INPUT TEXT",
            "SECRET ASSISTANT REPLY",
            "FULL ASSISTANT MESSAGE",
            "BODY CONTENT",
            "RAW STDIN",
            "RAW STDOUT",
            "RAW STDERR",
            "sk-secret-key",
            "tok-secret",
            "Bearer secret-bearer",
            "session=secret",
            "hunter2",
            "nested-secret",
            "nested-reply",
        ):
            self.assertNotIn(forbidden_value, raw_text)

        row = json.loads(raw_text.splitlines()[0])
        self.assertEqual(row["schema_version"], "adapter-audit.v1")
        self.assertEqual(row["platform"], "antigravity")
        self.assertEqual(row["session_id"], "11111111-1111-4111-8111-111111111111")
        self.assertEqual(row["hook_id"], "antigravity-intent")
        self.assertEqual(row["event"], "Stop")
        self.assertEqual(row["status"], "unresolved")
        details = row["details"]
        self.assertEqual(details["reason"], "transcript_truncated \\udcec")
        self.assertEqual(details["input_event_id"], "evt-001")
        self.assertEqual(details["response_id"], "resp-001")
        self.assertEqual(details["prompt_digest"], "sha256:" + "a" * 64)
        self.assertEqual(details["step_index"], 7)
        self.assertIs(details["fully_idle"], False)
        self.assertIs(details["continuation_active"], True)
        self.assertEqual(details["nested"], {"safe_code": "incomplete"})

        # None detail_fields produces empty structured details dict.
        path2 = self.ssl.append_adapter_audit(
            home=self.home,
            platform="aside",
            session_id="task-1",
            hook_id="aside-sync",
            event="watch",
            status="ok",
        )
        rows = [json.loads(line) for line in path2.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["details"], {})
        self.assertEqual(rows[-1]["status"], "ok")


class IsolatedRuntimeEntrypointTests(unittest.TestCase):
    """All 5 owned runtime scripts must run under `python -I -B -X utf8` from an empty CWD with no PYTHONPATH."""

    def _isolated_env(self, home: Path) -> dict[str, str]:
        ghost = home / ".ghost-alice"
        ledger = ghost / "session-intent"
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GHOST_ALICE_", "PYTHON", "GIT_"))
            and key not in {"CODEX_THREAD_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_HOME", "CLAUDE_CONFIG_DIR"}
        }
        env.update(
            HOME=str(home),
            USERPROFILE=str(home),
            TMPDIR=str(home),
            GHOST_ALICE_GHOST_ROOT=str(ghost),
            GHOST_ALICE_SESSION_INTENT_ROOT=str(ledger),
            GHOST_ALICE_OWNED_ROOT=str(home),
        )
        return env

    def _run_isolated(self, script_name: str, args: list[str], *, stdin_text: str = "{}") -> tuple[subprocess.CompletedProcess[str], Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        home = root / "home"
        empty_cwd = root / "empty-cwd"
        home.mkdir()
        empty_cwd.mkdir()
        # Drop poisoned sibling names in CWD to prove -I never imports from CWD.
        for decoy in ("install_destination.py", "state_retention.py", "ledger_access.py", "hook_definitions.py", "stop_notice.py"):
            (empty_cwd / decoy).write_text("raise RuntimeError('POISONED CWD IMPORT')\n", encoding="utf-8")

        env = self._isolated_env(home)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(SHARED / script_name), *args],
            input=stdin_text,
            text=True,
            capture_output=True,
            cwd=empty_cwd,
            env=env,
            timeout=30,
        )
        return proc, home

    def test_session_intent_analyzer_hook_runs_under_isolated_mode(self):
        proc, _ = self._run_isolated(
            "session_intent_analyzer_hook.py",
            ["--platform", "codex", "--context", "session_start", "--format", "json"],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["continue"])

    def test_io_trace_hook_runs_under_isolated_mode(self):
        payload = json.dumps({"session_id": "iso-io", "tool_name": "Read", "tool_input": {"file_path": "/tmp/x"}})
        proc, home = self._run_isolated("io_trace_hook.py", [], stdin_text=payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log = home / ".ghost-alice" / "io-trace.jsonl"
        self.assertTrue(log.is_file())
        row = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(row["session"], "iso-io")
        self.assertEqual(row["tool"], "Read")

    def test_pending_merge_precheck_hook_runs_under_isolated_mode(self):
        proc, _ = self._run_isolated(
            "pending_merge_precheck_hook.py",
            ["--platform", "codex", "--format", "json"],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["continue"])

    def test_context_gateway_runs_under_isolated_mode(self):
        proc, _ = self._run_isolated("context_gateway.py", ["--help"], stdin_text="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--config", proc.stdout)

    def test_claude_stop_verification_hook_runs_under_isolated_mode(self):
        proc, _ = self._run_isolated(
            "claude_stop_verification_hook.py",
            ["--platform", "claude"],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = json.loads(proc.stdout)
        self.assertTrue(body["continue"])
        self.assertIn("stop_notice", body)

    def test_owned_entrypoints_do_not_duplicate_shared_dir_on_reload(self):
        probe = (
            "import importlib, sys\n"
            f"shared = {str(SHARED)!r}\n"
            "sys.path.insert(0, shared)\n"
            "import claude_stop_verification_hook, context_gateway, io_trace_hook, "
            "pending_merge_precheck_hook, session_intent_analyzer_hook\n"
            "before = sys.path.count(shared)\n"
            "for mod in (claude_stop_verification_hook, context_gateway, io_trace_hook, "
            "pending_merge_precheck_hook, session_intent_analyzer_hook):\n"
            "    importlib.reload(mod)\n"
            "print(before == sys.path.count(shared))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c", probe],
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "True")


if __name__ == "__main__":
    unittest.main()

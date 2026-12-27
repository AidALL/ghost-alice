"""Exercise the project adapters without modifying an application profile."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/project_adapters.py"


class ProjectAdapters(unittest.TestCase):
    def load_adapters(self):
        # The CLI loads installer modules lazily when run() builds the project payload.
        paths = [str(ROOT / "scripts"), str(ROOT / "_shared"), str(ROOT), *sys.path]
        self.enterContext(mock.patch.object(sys, "path", paths))
        import project_adapters
        return project_adapters

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # Windows runners can expose TEMP through an 8.3 alias. The hook
        # accepts only transcript paths under the resolved profile directory.
        self.project = Path(temp.name).resolve() / "샘플 project"
        self.project.mkdir()
        self.agents = self.project / "AGENTS.md"
        self.hooks = self.project / ".agents/hooks.json"
        self.private = self.project / ".agents/ghost-alice"
        self.router = self.project / ".agents/skills/task-router/SKILL.md"

    def run_cli(self, *args, ok=True):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args, "--project", str(self.project)],
            cwd=self.project.parent, capture_output=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout

    def test_antigravity_intent_lifecycle(self):
        self.run_cli("install", "aside", "antigravity", "--observe")
        passive = self.hooks.read_bytes()
        self.run_cli("install", "antigravity", "--intent")
        self.run_cli("doctor", "antigravity", "aside")
        handlers = json.loads(self.hooks.read_bytes())["ghost-alice"]
        for name in ("SessionStart", "PreInvocation", "Stop"):
            self.assertTrue(any("intent.py" in h["command"] for h in handlers[name]))
        self.run_cli("install", "antigravity", "--no-observe")
        self.assertEqual(set(json.loads(self.hooks.read_bytes())["ghost-alice"]), {"SessionStart", "PreInvocation", "Stop"})
        self.assertFalse((self.private / "observe.py").exists())
        self.run_cli("install", "antigravity", "--no-intent", "--observe")
        self.assertEqual(self.hooks.read_bytes(), passive)
        self.assertFalse((self.private / "intent.py").exists())
        self.run_cli("install", "aside", "--intent", ok=False)

    def test_antigravity_records_only_bound_explicit_user_steps(self):
        self.run_cli("install", "antigravity", "--intent")
        home = self.project.parent
        sid = str(uuid.uuid4())
        transcript = home / ".gemini/antigravity/brain" / sid / ".system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        ledger = home / "ledger"
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                   GHOST_ALICE_SESSION_INTENT_ROOT=str(ledger), GHOST_ALICE_GHOST_ROOT=str(home / "ghost"))
        prompt = "  같은 요청\n두 번째 줄 🧪  "
        event = dict(hookEventName="PreInvocation", workspacePaths=[str(self.project)], conversationId=sid,
                     rootConversationId=sid, transcriptPath=str(transcript), lastUserInput=prompt)

        def invoke(**change):
            proc = subprocess.run([sys.executable, "-I", "-B", str(self.private / "intent.py")],
                                  input=json.dumps({**event, **change}).encode(), cwd=home, env=env,
                                  capture_output=True, check=True)
            self.assertNotIn(prompt.encode(), proc.stdout + proc.stderr)
            return json.loads(proc.stdout)

        def append(index, **change):
            row = dict(step_index=index, type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
                       content="<USER_REQUEST>\n" + prompt + "\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nprivate")
            with transcript.open("ab") as stream:
                stream.write(json.dumps({**row, **change}).encode() + b"\n")

        append(0)
        whole = json.loads(transcript.read_bytes())["content"]
        for invalid in [dict(rootConversationId=str(uuid.uuid4())), dict(conversationId="../unsafe"),
                        dict(lastUserInput=whole), dict(lastUserInput=prompt.strip()),
                        dict(workspacePaths=[]), dict(lastUserInput="different"), dict(hookEventName="Stop"),
                        dict(transcriptPath=str(home / "other.jsonl"))]:
            self.assertEqual(invoke(**invalid), {})
        self.assertFalse(ledger.exists())
        receipt = invoke(hookEventName="SessionStart")["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("session-intent-session-receipt.v2", receipt)
        self.assertIn(sid, receipt)
        self.assertNotIn("state_path", receipt)
        for number in (0, 1, 2):
            self.assertEqual(invoke(invocationNum=number), {})
        append(1, type="PLANNER_RESPONSE")
        self.assertEqual(invoke(), {})
        append(2)
        self.assertEqual(invoke(), {})
        append(1)
        self.assertEqual(invoke(), {})
        append(3, source="SYSTEM")
        self.assertEqual(invoke(), {})
        append(4, truncated_fields=["content"])
        self.assertEqual(invoke(), {})
        with transcript.open("ab") as stream:
            stream.write(b'{"step_index":5')
        self.assertEqual(invoke(), {})
        skills = self.project / ".agents/skills"
        # The installed ledger loads its sibling helpers by name. Restore the
        # checkout's modules as well as its import path before the next test.
        with mock.patch.dict(sys.modules), mock.patch.object(sys, "path", [str(skills / "_shared"), *sys.path]):
            import ledger_access
            core = ledger_access.load_ledger(skills / "session-intent-analyzer/scripts/session_intent_ledger.py")
            coords = dict(root=ledger, platform="antigravity", session_id=sid)
            events = core.read_session_events(**coords)
            self.assertEqual([e["link_key"] for e in events], ["antigravity:user:0", "antigravity:user:2"])
            ids = [e["input_event_id"] for e in events]
            self.assertNotEqual(*ids)
            for eid in ids:
                self.assertEqual(core.read_input_text(**coords, input_event_id=eid)["text"], prompt)
            core.record_turn(**coords, expected_input_event_id=ids[-1], expected_revision=2,
                             intent_delta={"routing_summary": "same core"})
            state = core.read_session_state(**coords)
            self.assertEqual((state["answered_input_event_id"], state["routing_summary"]), (ids[-1], "same core"))
        self.run_cli("uninstall", "antigravity")
        self.assertFalse(self.hooks.exists())
        self.assertTrue(ledger.is_dir())

    def test_antigravity_full_transcript_is_the_named_source_not_a_fallback(self):
        self.run_cli("install", "antigravity", "--intent")
        home = self.project.parent
        ledger = home / "ledger"
        sid = str(uuid.uuid4())
        logs = home / ".gemini/antigravity/brain" / sid / ".system_generated/logs"
        logs.mkdir(parents=True)
        full = logs / "transcript_full.jsonl"
        short = logs / "transcript.jsonl"
        prompt = "같은 요청\n" + "여러 줄과 🧪  " * 310
        row = dict(step_index=0, type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
                   content=f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nprivate")
        short.write_bytes(json.dumps(dict(row, content=prompt[:100], truncated_fields=["content"])).encode() + b"\n")
        full.write_bytes(json.dumps(row).encode() + b"\n")
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                   GHOST_ALICE_SESSION_INTENT_ROOT=str(ledger), GHOST_ALICE_GHOST_ROOT=str(home / "ghost"))

        def invoke(path, **changes):
            payload = dict(hookEventName="PreInvocation", workspacePaths=[str(self.project)], conversationId=sid,
                           rootConversationId=sid, transcriptPath=str(path), lastUserInput=prompt, invocationNum=0)
            payload.update(changes)
            result = subprocess.run([sys.executable, "-I", "-B", str(self.private / "intent.py")],
                                    env=env, cwd=home, input=json.dumps(payload).encode(), capture_output=True,
                                    check=True)
            self.assertEqual(result.stderr, b"")
            response = json.loads(result.stdout)
            self.assertNotIn(json.dumps(prompt)[1:-1], json.dumps(response))
            self.assertNotIn(json.dumps("여러 줄과 🧪")[1:-1], json.dumps(response))
            return response

        wrong = logs / "transcript_full_copy.jsonl"
        wrong.write_bytes(full.read_bytes())
        for path in (short, wrong):
            self.assertEqual(invoke(path), {})
        other = str(uuid.uuid4())
        self.assertEqual(invoke(full, conversationId=other, rootConversationId=other), {})
        for changes in (dict(lastUserInput=prompt.strip()), dict(workspacePaths=[]),
                        dict(conversationId=str(uuid.uuid4())), dict(rootConversationId=str(uuid.uuid4()))):
            self.assertEqual(invoke(full, **changes), {})
        # Never repair a truncated selected source with a complete sibling, in either direction.
        valid, truncated = full.read_bytes(), short.read_bytes()
        short.write_bytes(valid)
        full.write_bytes(truncated)
        self.assertEqual(invoke(full), {})
        self.assertFalse(ledger.exists())
        full.write_bytes(valid)
        first = invoke(full)
        self.assertIn("injectSteps", first)
        self.assertEqual(invoke(short), {})
        self.assertEqual(invoke(full, invocationNum=1), {})
        with full.open("ab") as stream:
            stream.write(json.dumps(dict(row, step_index=3)).encode() + b"\n")
        self.assertIn("injectSteps", invoke(full))
        self.assertEqual(invoke(full), {})
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect((ledger / "ghost-state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            saved = db.execute("SELECT input_event_id,input_text FROM core_input_texts WHERE session_id=?",
                               (sid,)).fetchall()
        self.assertEqual(len({event for event, _ in saved}), 2)
        self.assertEqual([body for _, body in saved], [prompt, prompt])

    def test_aside_project(self):
        agents_md = self.project / "AGENTS.md"
        original = "# Existing rules\n\n- Keep this line.\n- 기존 지침 유지\n".encode("utf-8")
        agents_md.write_bytes(original)
        self.run_cli("install", "aside")
        installed = agents_md.read_bytes()
        self.assertEqual(installed.count(original), 1)
        self.assertIn(b".agents/ghost-alice/common-governance.md", installed)
        for relative in (
            ".agents/ghost-alice/common-governance.md",
            ".agents/skills/task-router/SKILL.md",
            ".agents/skills/verification-before-completion/SKILL.md",
        ):
            with self.subTest(path=relative):
                path = self.project / relative
                self.assertTrue(path.is_file())
                self.assertTrue(path.read_text(encoding="utf-8").strip())
        self.assertFalse(self.hooks.exists())
        self.run_cli("doctor", "aside")
        self.run_cli("uninstall", "aside")
        self.assertEqual(agents_md.read_bytes(), original)
        self.assertFalse(self.router.exists())

    def test_event_metadata(self):
        sys.path.insert(0, str(ROOT))
        try:
            from platforms.antigravity.observe import normalize_event
        finally:
            sys.path.pop(0)
        noisy = {
            "conversationId": "private", "lastUserInput": "secret", "error": "stack trace",
            "toolName": "run_command", "toolInput": {"cmd": "dir"}, "reply": "assistant answer",
        }
        for event in ("SessionStart", "PreToolUse", "PostToolUse"):
            payload = {"hookEventName": event, "invocationNum": 2, **noisy}
            self.assertEqual(normalize_event(payload), {"event": event})
        for event in ("PreInvocation", "PostInvocation"):
            for num in (0, 3):
                payload = {"hookEventName": event, "invocationNum": num, **noisy}
                self.assertEqual(normalize_event(payload), {"event": event, "invocation": num})
            for bad in (True, False, -1, "1", 1.0, None, [0], {"n": 0}):
                payload = {"hookEventName": event, "invocationNum": bad, **noisy}
                self.assertEqual(normalize_event(payload), {"event": event})
        for reason in (
            "NO_TOOL_CALL", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS",
            "MAX_TOKEN_BUDGET_EXCEEDED", "ERROR", "USER_CANCELED", "TERMINAL_STEP_TYPE",
            "TERMINAL_CUSTOM_HOOK", "INJECTED_RESPONSE",
        ):
            payload = {"hookEventName": "Stop", "terminationReason": reason, **noisy}
            self.assertEqual(normalize_event(payload), {"event": "Stop", "reason": reason})
        for bad in ("CUSTOM", "no_tool_call", "", None, 1, ["ERROR"], {"r": "ERROR"}):
            payload = {"hookEventName": "Stop", "terminationReason": bad, "reason": "ERROR"}
            self.assertEqual(normalize_event(payload), {"event": "Stop", "reason": "UNKNOWN"})
        for invalid in (None, [], 123, True, {}, {"event": "Stop"}, "Stop"):
            self.assertIsNone(normalize_event(invalid))
        for invalid in (None, "", "stop", "Stop ", 1, True, ["Stop"], {"name": "Stop"}):
            self.assertIsNone(normalize_event({"hookEventName": invalid}))

    def test_optional_hook_is_passive_even_when_incomplete(self):
        self.run_cli("install", "antigravity")
        self.assertFalse(self.hooks.exists())
        self.run_cli("install", "antigravity", "--observe")
        config = json.loads(self.hooks.read_bytes())["ghost-alice"]
        command = config["Stop"][0]["command"]
        self.assertEqual(config["PreToolUse"][0]["hooks"][0]["command"], command)
        self.assertEqual(config["PostInvocation"][0]["command"], command)
        stop = self.private / "observations/Stop.json"
        for payload, expected in (
            (b"broken", None),
            (b'{"hookEventName":"Stop"}', {"event": "Stop", "reason": "UNKNOWN"}),
            (b'{"hookEventName":"Stop","terminationReason":"USER_CANCELED",'
             b'"lastUserInput":"secret","fullyIdle":false,"continuationActive":true}',
             {"event": "Stop", "reason": "USER_CANCELED", "fullyIdle": False}),
        ):
            proc = subprocess.run(command, shell=True, input=payload, cwd=self.project.parent,
                                  capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout), {})
            self.assertEqual(json.loads(stop.read_bytes()) if stop.exists() else None, expected)
        self.assertIn("Local samples: Stop", self.run_cli("doctor", "antigravity"))
        self.run_cli("uninstall", "antigravity")
        self.assertFalse(stop.exists())
        self.assertFalse(self.hooks.exists())
        self.assertFalse(self.agents.exists())

    def test_shared_install_preserves_existing_files_and_new_edits(self):
        original = b"\xef\xbb\xbf# Team rules\r\nNo final newline"
        self.agents.write_bytes(original)
        self.hooks.parent.mkdir()
        other = b'{\r\n  "custom": {"Stop": []}\r\n}\r\n'
        self.hooks.write_bytes(other)
        self.run_cli("install", "antigravity", "--observe")
        self.run_cli("install", "aside")
        before = [p.stat().st_mtime_ns for p in (self.router, self.hooks, self.agents)]
        self.run_cli("install", "aside", "antigravity")
        self.assertEqual(before, [p.stat().st_mtime_ns for p in (self.router, self.hooks, self.agents)])
        self.agents.write_bytes(b"# Added\n" + self.agents.read_bytes())
        self.run_cli("uninstall", "antigravity")
        self.assertEqual(self.hooks.read_bytes(), other)
        self.assertTrue(self.router.is_file())
        self.run_cli("doctor", "aside")
        self.run_cli("uninstall", "aside")
        self.assertEqual(self.agents.read_bytes(), b"# Added\n" + original)

    def test_uninstall_aside_first_and_keep_new_hook(self):
        self.run_cli("install", "aside", "antigravity", "--observe")
        hooks = json.loads(self.hooks.read_bytes())
        hooks["new"] = {"Stop": []}
        self.hooks.write_text(json.dumps(hooks), encoding="utf-8")
        self.run_cli("uninstall", "aside")
        self.assertTrue(self.router.exists())
        self.run_cli("doctor", "antigravity")
        self.run_cli("uninstall", "antigravity")
        self.assertEqual(json.loads(self.hooks.read_bytes()), {"new": {"Stop": []}})
        self.assertFalse(self.router.exists())

    def test_disable_observation_without_uninstalling_either_host(self):
        self.run_cli("install", "aside", "antigravity", "--observe")
        before = self.router.stat().st_mtime_ns
        self.run_cli("install", "antigravity", "--no-observe")
        self.assertFalse(self.hooks.exists())
        self.assertFalse((self.private / "observe.py").exists())
        self.assertEqual(self.router.stat().st_mtime_ns, before)
        self.run_cli("doctor", "aside", "antigravity")

    def test_preflight_protects_existing_owners_and_edits(self):
        self.router.parent.mkdir(parents=True)
        self.router.write_bytes(b"mine")
        self.run_cli("install", "aside", ok=False)
        self.assertFalse(self.agents.exists())
        self.assertEqual(self.router.read_bytes(), b"mine")
        self.router.unlink()
        for data in (b'{"ghost-alice":{}}', b'{"a":1,"a":2}', b'bad', b'[]'):
            self.hooks.write_bytes(data)
            self.run_cli("install", "antigravity", "--observe", ok=False)
            self.assertFalse(self.router.exists())
            self.assertEqual(self.hooks.read_bytes(), data)
        self.run_cli("install", "aside")
        self.router.write_bytes(b"local edits")
        original = self.agents.read_bytes()
        for action in ("install", "doctor", "uninstall"):
            self.run_cli(action, "aside", ok=False)
            self.assertEqual(self.router.read_bytes(), b"local edits")
            self.assertEqual(self.agents.read_bytes(), original)

    def test_managed_block_and_manifest_are_checked_before_changes(self):
        self.run_cli("install", "aside")
        original = self.agents.read_bytes()
        self.agents.write_bytes(original.replace(b"Aside", b"Modified"))
        self.run_cli("uninstall", "aside", ok=False)
        self.assertTrue(self.router.exists())
        self.agents.write_bytes(original)
        manifest = self.private / "manifest.json"
        data = json.loads(manifest.read_bytes())
        data["files"]["../../outside"] = "0" * 64
        manifest.write_text(json.dumps(data), encoding="utf-8")
        self.run_cli("uninstall", "aside", ok=False)
        self.assertTrue(self.router.exists())

    def test_refuse_link_to_external_directory(self):
        outside = self.project.parent / "external"
        outside.mkdir()
        try:
            self.hooks.parent.symlink_to(outside, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            subprocess.run([
                "powershell.exe", "-NoProfile", "-Command",
                "New-Item -ItemType Junction -Path '.agents' -Target '../external' -ErrorAction Stop",
            ], cwd=self.project, check=True, capture_output=True)
        self.run_cli("install", "aside", ok=False)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(self.agents.exists())

    def test_observer_collisions_and_edited_hook(self):
        stop = self.private / "observations/Stop.json"
        stop.parent.mkdir(parents=True)
        stop.write_bytes(b"mine")
        self.run_cli("install", "antigravity", "--observe", ok=False)
        self.assertEqual(stop.read_bytes(), b"mine")
        self.assertFalse(self.hooks.exists())
        stop.unlink()
        self.run_cli("install", "antigravity", "--observe")
        self.hooks.write_bytes(b'{"ghost-alice":{"Stop":[]}}')
        self.run_cli("uninstall", "antigravity", ok=False)
        self.assertTrue(self.router.exists())
        self.assertEqual(self.hooks.read_bytes(), b'{"ghost-alice":{"Stop":[]}}')

    def test_failure_rolls_back_changes(self):
        original = b"existing rules"
        self.agents.write_bytes(original)
        adapters = self.load_adapters()
        original_write = adapters.write

        def fail_once(path, content):
            if path == self.private / "manifest.json":
                raise OSError("injected failure")
            original_write(path, content)

        with mock.patch.object(adapters, "write", side_effect=fail_once):
            with self.assertRaisesRegex(OSError, "injected failure"):
                adapters.run(self.project, "install", {"aside", "antigravity"}, True)
        self.assertEqual(self.agents.read_bytes(), original)
        self.assertFalse(self.router.exists())
        self.assertFalse(self.hooks.exists())

    def test_removing_one_host_does_not_upgrade_shared_skills(self):
        self.run_cli("install", "aside", "antigravity")
        original = self.router.read_bytes()
        adapters = self.load_adapters()
        modified = adapters.payload()
        modified[".agents/skills/task-router/SKILL.md"] = ROOT / "README.md"
        with mock.patch.object(adapters, "payload", return_value=modified):
            adapters.run(self.project, "uninstall", {"aside"}, None)
            self.assertEqual(self.router.read_bytes(), original)
            adapters.run(self.project, "install", {"antigravity"}, None)
            self.assertEqual(self.router.read_bytes(), (ROOT / "README.md").read_bytes())

    def test_empty_project_directories_survive(self):
        self.router.parent.mkdir(parents=True)
        self.run_cli("install", "aside")
        self.run_cli("uninstall", "aside")
        self.assertTrue(self.router.parent.is_dir())
        self.assertFalse(self.private.exists())

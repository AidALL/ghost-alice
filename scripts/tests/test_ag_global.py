"""Run the user-level Antigravity hook from unrelated working directories."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid

from scripts.tests.test_ag_reply import PROMPT, ROOT, reply, user


def install(folder):
    script = folder / "intent.py"
    folder.mkdir(parents=True)
    shutil.copyfile(ROOT / "platforms/antigravity/intent.py", script)
    for source in ("_shared", "session-intent-analyzer/scripts"):
        shutil.copytree(ROOT / source, folder.parent / "skills" / source,
                        ignore=shutil.ignore_patterns("test_*", "tests", "__pycache__"))
    return script


class GlobalAntigravity(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.script = install(self.home / ".ghost-alice/adapters/bin")
        self.ledger = self.home / ".ghost-alice/session-intent"
        self.project = self.home / "첫 프로젝트"
        self.project.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CODEX_", "GHOST_ALICE_"))}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home),
                        GHOST_ALICE_SESSION_INTENT_ROOT=str(self.ledger))

    def conversation(self, *projects, app="antigravity"):
        sid = str(uuid.uuid4())
        path = self.home / ".gemini" / app / "brain" / sid / ".system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        return dict(conversationId=sid, rootConversationId=sid, transcriptPath=str(path),
                    workspacePaths=list(map(str, projects)), cwd=str(projects[0]) if projects else "",
                    lastUserInput=PROMPT)

    def write(self, payload, *rows):
        Path(payload["transcriptPath"]).write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))

    def invoke(self, payload, event="PreInvocation", *, project_hook=None, **changes):
        command = [sys.executable, "-I", "-B", str(project_hook or self.script)]
        if not project_hook:
            command.append("--global")
        data = dict(payload, hookEventName=event, **changes)
        if event == "Stop":
            data.setdefault("continuationActive", False)
        process = subprocess.run(command, env=self.env, cwd=self.project, input=json.dumps(data).encode(),
                                 capture_output=True, check=True)
        self.assertEqual(process.stderr, b"")
        self.assertNotIn(json.dumps(PROMPT)[1:-1], process.stdout.decode())
        return json.loads(process.stdout)

    def traces(self, payload):
        env = dict(self.env, GHOST_ALICE_PLATFORM="antigravity", GHOST_ALICE_SESSION_ID=payload["conversationId"])
        tool = self.script.parent.parent / "skills/_shared/completion_assessment.py"
        return json.loads(subprocess.check_output([sys.executable, "-B", str(tool), "trace-replies"],
                                                 cwd=self.home, env=env))

    def inputs(self, payload):
        database = (self.ledger / "ghost-state.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(database, uri=True)) as db:
            return db.execute("SELECT input_event_id, input_text FROM core_input_texts WHERE session_id=? "
                              "ORDER BY event_sequence", (payload["conversationId"],)).fetchall()

    def test_global_reader_rejects_foreign_ledger_and_honors_registered_location(self):
        payload = self.conversation(self.project)
        self.write(payload, user(0))
        other = self.home / "another"
        self.env["GHOST_ALICE_SESSION_INTENT_ROOT"] = str(other)
        self.assertEqual(self.invoke(payload), {})
        self.assertFalse(other.exists())
        config = self.home / ".ghost-alice/config.json"
        config.write_text(json.dumps({"install_locations": {"antigravity": {"ledger_root": str(other)}}}),
                          encoding="utf-8")
        self.assertIn("injectSteps", self.invoke(payload))
        self.assertTrue((other / "ghost-state.sqlite3").is_file())

    def test_one_hook_handles_unrelated_projects_and_standalone_conversations(self):
        other = self.home / "another"
        other.mkdir()
        # The process cwd need not equal the active workspace. Neither provides code.
        (self.project / "json.py").write_text("raise RuntimeError('loaded cwd')", encoding="utf-8")
        trap = other / ".agents/skills/_shared"
        trap.mkdir(parents=True)
        (trap / "ledger_access.py").write_text("raise RuntimeError('loaded workspace')", encoding="utf-8")
        for payload in (self.conversation(self.project), self.conversation(other, app="antigravity-cli"),
                        self.conversation(other, self.project), self.conversation(app="antigravity-ide")):
            with self.subTest(workspaces=payload["workspacePaths"]):
                start = self.invoke(payload, "SessionStart")
                self.assertIn("injectSteps", start)
                receipt = start["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("session-intent-session-receipt.v2", receipt)
                self.assertIn(payload["conversationId"], receipt)
                self.write(payload, user(0))
                self.assertEqual(self.invoke(payload), {})
                self.assertEqual(self.invoke(payload, invocationNum=1), {})
                answer = "reply for " + payload["conversationId"]
                self.write(payload, user(0), reply(1, answer))
                self.assertEqual(self.invoke(payload, "Stop", terminationReason="NO_TOOL_CALL", fullyIdle=True), {})
                traces = self.traces(payload)
                self.assertEqual([(t["request"]["text"], t["text"]) for t in traces], [(PROMPT, answer)])
                self.assertEqual(self.inputs(payload), [(traces[0]["observed_input_id"], PROMPT)])
        self.assertFalse((self.project / ".agents").exists())
        self.assertFalse((other / ".agents/ghost-alice").exists())

    def test_project_and_global_delivery_share_turn_identity_and_confirm_only_same_turn(self):
        local = install(self.project / ".agents/ghost-alice")
        payload = self.conversation(self.project)
        earlier = [user(0), reply(1, "unbound"), user(2)]
        self.write(payload, *earlier)
        self.assertIn("injectSteps", self.invoke(payload, project_hook=local))
        self.assertEqual(self.invoke(payload), {})
        self.write(payload, *earlier, reply(3, "first"), user(4))
        self.invoke(payload)
        self.assertEqual(self.invoke(payload, project_hook=local), {})
        self.write(payload, *earlier, reply(3, "first"), user(4), reply(5, "second"))
        self.invoke(payload, "Stop", terminationReason="NO_TOOL_CALL", fullyIdle=True)
        self.invoke(payload, "Stop", project_hook=local, terminationReason="NO_TOOL_CALL", fullyIdle=True)
        traces = self.traces(payload)
        self.assertEqual([(t["turn_id"], t["text"]) for t in traces], [("4", "second")])
        self.assertEqual(len(self.inputs(payload)), 2)
        self.write(payload, *earlier)
        self.assertEqual(self.invoke(payload), {})
        self.assertEqual(self.traces(payload), traces)
        self.assertEqual(self.inputs(payload)[-1], (traces[0]["observed_input_id"], PROMPT))

    def test_session_start_without_transcript_and_invalid_stop(self):
        payload = self.conversation()
        start = {k: v for k, v in payload.items() if k not in ("transcriptPath", "lastUserInput")}
        self.assertIn("injectSteps", self.invoke(start, "SessionStart"))
        self.write(payload, user(0))
        self.invoke(payload)
        self.write(payload, user(0), reply(1, "not accepted"))
        for changes in (dict(rootConversationId=str(uuid.uuid4())), dict(fullyIdle=False),
                        dict(terminationReason="USER_CANCELED"), dict(cwd=str(self.project))):
            self.assertEqual(self.invoke(payload, "Stop", **changes), {})
        self.assertEqual(len(self.inputs(payload)), 1)
        self.assertEqual(self.traces(payload), [])

    def test_invalid_workspace_or_conversation_cannot_receive_or_record(self):
        payload = self.conversation(self.project)
        self.write(payload, user(0))
        other = self.conversation(self.project)
        self.write(other, user(0))
        for change in (dict(workspacePaths=None), dict(workspacePaths=str(self.project)),
                       dict(workspacePaths=[]), dict(workspacePaths=[str(self.project), "relative"]),
                       dict(workspacePaths=[None]), dict(workspacePaths=[str(self.project) + "\0"]),
                       dict(conversationId="../bad", rootConversationId="../bad"),
                       dict(rootConversationId=other["conversationId"]),
                       dict(transcriptPath=other["transcriptPath"]),
                       dict(transcriptPath=str(self.project / "transcript.jsonl"))):
            with self.subTest(change=change):
                for event in ("SessionStart", "PreInvocation"):
                    self.assertEqual(self.invoke(payload, event, **change), {})
        for key in ("rootConversationId", "workspacePaths"):
            self.assertEqual(self.invoke({k: v for k, v in payload.items() if k != key}), {})
        standalone = self.conversation()
        del standalone["cwd"]
        self.assertEqual(self.invoke(standalone, "SessionStart"), {})
        self.assertEqual(self.invoke(payload, lastUserInput=PROMPT.strip()), {})
        self.write(payload, dict(user(0), source="SYSTEM"))
        self.assertEqual(self.invoke(payload), {})
        self.assertFalse(self.ledger.exists())


if __name__ == "__main__":
    unittest.main()

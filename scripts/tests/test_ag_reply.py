"""Exercise the Antigravity intent hook against a temporary project and Core."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import uuid


ROOT = Path(__file__).resolve().parents[2]
PROMPT = "  같은 요청\n둘째 줄 🧪  "


def user(index, prompt=PROMPT):
    return dict(step_index=index, type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
                content=f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nprivate")


def reply(index, text, **changes):
    row = dict(step_index=index, type="PLANNER_RESPONSE", source="MODEL", status="DONE", content=text)
    return {**row, **changes}


class AntigravityReply(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = home / "project"
        self.project.mkdir()
        self.sid = str(uuid.uuid4())
        logs = home / ".gemini/antigravity/brain" / self.sid / ".system_generated/logs"
        logs.mkdir(parents=True)
        self.path = logs / "transcript_full.jsonl"
        self.coords = dict(root=home / "ledger", platform="antigravity", session_id=self.sid)
        # Restoring the native Windows environment drops empty Git config values.
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                   GHOST_ALICE_GHOST_ROOT=str(home / "ghost"),
                   GHOST_ALICE_SESSION_INTENT_ROOT=str(self.coords["root"]))
        self.enterContext(mock.patch.object(os, "environ", env))
        self.enterContext(mock.patch.object(sys, "path", [str(ROOT / "_shared"), str(ROOT), *sys.path]))
        import ledger_access
        from platforms.antigravity import intent
        self.core = ledger_access.load_ledger()
        self.receive = intent.receive

    def write(self, *rows):
        self.path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))

    def invoke(self, event="Stop", **changes):
        payload = dict(hookEventName=event, workspacePaths=[str(self.project)], conversationId=self.sid,
                       rootConversationId=self.sid, transcriptPath=str(self.path), lastUserInput=PROMPT)
        if event == "Stop":
            payload.update(terminationReason="NO_TOOL_CALL", fullyIdle=True)
        return self.receive({**payload, **changes}, self.project)

    def inputs(self):
        return [e for e in self.core.read_session_events(**self.coords) if e["event"] == "input-observed"]

    def traces(self):
        return self.core.reply_traces(**self.coords)

    def test_stop_records_only_final_content_once_against_original_input(self):
        self.write(user(0))
        self.invoke("PreInvocation")
        inputs = self.inputs()
        self.assertEqual(len(inputs), 1)
        final = "  최종 답변\n🧪  "
        self.write(user(0), reply(1, "progress", tool_calls=[{"name": "tool"}]),
                   dict(type="GENERIC", step_index=2, content="tool output"),
                   reply(3, final, thinking="private"))
        self.invoke("PreInvocation")
        self.assertEqual(self.traces(), [])
        self.assertEqual(self.invoke(), "")
        self.assertEqual(self.invoke(), "")
        self.assertEqual(self.inputs(), inputs)
        traces = self.traces()
        self.assertEqual(len(traces), 1)
        trace = traces[0]
        self.assertEqual(trace["observed_input_id"], inputs[0]["input_event_id"])
        self.assertIsNone(trace["input_event_id"])
        self.assertEqual((trace["turn_id"], trace["reply_event_id"]), ("0", "antigravity:reply:3"))
        self.assertEqual((trace["request"]["text"], trace["text"]), (PROMPT, final))

    def test_next_input_recovers_missed_stop_without_conflating_identical_prompts(self):
        self.write(user(0))
        self.invoke("PreInvocation")
        self.write(user(0), reply(1, "first"), user(2))
        self.invoke("PreInvocation")
        self.assertEqual([t["text"] for t in self.traces()], ["first"])
        self.write(user(0), reply(1, "first"), user(2), reply(3, "second"))
        self.invoke()
        self.invoke()
        inputs = self.inputs()
        self.assertEqual([e["link_key"] for e in inputs], ["antigravity:user:0", "antigravity:user:2"])
        self.assertEqual([(t["observed_input_id"], t["text"]) for t in self.traces()],
                         [(inputs[0]["input_event_id"], "first"), (inputs[1]["input_event_id"], "second")])

    def test_stop_never_creates_inputs_or_links_a_rewritten_prompt(self):
        self.write(user(0), reply(1, "unbound"))
        self.invoke()
        self.assertEqual(self.inputs(), [])
        self.invoke("PreInvocation")
        self.write(user(0, "changed"), reply(1, "rewritten"))
        self.invoke(lastUserInput="changed")
        self.assertEqual(len(self.inputs()), 1)
        self.assertEqual(self.traces(), [])

    def test_generated_input_does_not_end_a_turn_for_recovery(self):
        self.write(user(0))
        self.invoke("PreInvocation")
        self.write(user(0), reply(1, "still working"), dict(user(2), source="SYSTEM"), user(3))
        self.invoke()
        self.assertEqual(self.traces(), [])

    def test_interrupted_or_busy_stop_does_not_publish_a_response(self):
        self.write(user(0))
        self.invoke("PreInvocation")
        self.write(user(0), reply(1, "not final"))
        for change in (dict(terminationReason="USER_CANCELED"), dict(terminationReason="ERROR"),
                       dict(terminationReason="MAX_INVOCATIONS"), dict(fullyIdle=False)):
            with self.subTest(change=change):
                self.invoke(**change)
                self.assertEqual(self.traces(), [])

    def test_rejects_unbound_and_ambiguous_stops(self):
        self.write(user(0))
        self.invoke("PreInvocation")
        self.write(user(0), reply(1, "final"))
        other = str(uuid.uuid4())
        for change in (dict(rootConversationId=other), dict(conversationId=other, rootConversationId=other),
                       dict(workspacePaths=[str(self.project.parent)]), dict(lastUserInput=PROMPT.strip()),
                       dict(transcriptPath=str(self.path.with_name("different.jsonl")))):
            with self.subTest(change=change):
                self.invoke(**change)
                self.assertEqual(self.traces(), [])
        for tail in (reply(2, "tool", tool_calls=[{}]), reply(2, "partial", truncated_fields=["content"]),
                     reply(2, "pending", status="RUNNING"), reply(2, "system", source="SYSTEM"),
                     reply(2, "tool output", type="GENERIC"), reply(2, " "), reply(2, None),
                     reply(1, "duplicate"), reply(0, "backwards"), reply(True, "invalid")):
            with self.subTest(tail=tail):
                self.write(user(0), reply(1, "progress"), tail)
                self.invoke()
                self.assertEqual(self.traces(), [])
        self.write(user(0), reply(1, "progress"))
        with self.path.open("ab") as stream:
            stream.write(b'{"step_index":2')
        self.invoke()
        self.assertEqual(self.traces(), [])


if __name__ == "__main__":
    unittest.main()

"""One native identity, one observed pair, independent of a model declaration."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


class HostPairing(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "_shared"), *sys.path]))
        import ledger_access
        self.core = ledger_access.load_ledger()
        self.scope = dict(root=Path(self.enterContext(tempfile.TemporaryDirectory())) / "ledger",
                          platform="antigravity", session_id="test-parity")
        self.turn = dict(turn_id="0", prompt=" same\n", text=" answer ", response_id="reply:1", link_key="step:0")

    def test_one_turn_has_one_provable_input_and_one_final(self):
        with self.core.storage_transaction(self.scope["root"]) as db:
            def add(**changes):
                return self.core.record_host_reply(**self.scope, transaction=db, **{**self.turn, **changes})

            self.assertFalse(add())
            for key in ["step:0", "step:2", "multiple", "multiple"]:
                self.core.record_turn(**self.scope, transaction=db, link_key=key, raw_input=" same\n")
            self.assertFalse(add(prompt="same"))
            self.assertFalse(add(link_key="multiple"))
            self.assertTrue(add())
            self.assertFalse(add())
            self.assertFalse(add(text="other", response_id="reply:3"))
            self.assertFalse(add(turn_id="2", link_key="step:2"))
            self.assertTrue(add(turn_id="2", link_key="step:2", response_id="reply:3"))
        rows = self.core.reply_traces(**self.scope)
        self.assertEqual([r["status"] for r in rows], ["host-turn"] * 2)
        self.assertEqual(len({r["observed_input_id"] for r in rows}), 2)
        self.assertTrue(all(r["input_event_id"] is None and r["request"]["text"] == " same\n" for r in rows))

    def test_staged_input_is_reused_and_profile_cannot_change(self):
        self.scope.update(platform="aside")
        item = dict(self.scope, turn_id="t1", prompt="hello", trigger="tasks-page", source_profile="0")
        with self.core.storage_transaction(self.scope["root"]) as db:
            first = self.core.record_host_input(**item, transaction=db)
            self.assertEqual(first, self.core.record_host_input(**item, transaction=db))
            for changes in [dict(source_profile="1", turn_id="other"), dict(prompt="different")]:
                with self.assertRaises(ValueError):
                    self.core.record_host_input(**{**item, **changes}, transaction=db)
            self.assertTrue(self.core.record_host_turn(**item, transaction=db, text="ok", response_id="r"))
        rows = self.core.reply_traces(**self.scope)
        self.assertEqual([r["observed_input_id"] for r in rows], [first["input_event_id"]])
        self.assertEqual(self.core.list_input_records(**self.scope)["input_count"], 1)

    def test_claude_stop_observes_native_pair_once(self):
        from test_claude_reply import ClaudeReplyTests, turn, SESSION, PROMPT, ANSWER
        import stop_notice
        case = ClaudeReplyTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.scope.update(platform="claude", session_id=SESSION)
        env = dict(GHOST_ALICE_SESSION_INTENT_ROOT=str(self.scope["root"]), CLAUDE_CONFIG_DIR=str(case.home))
        for label in ("first", "second"):
            self.core.record_turn(**self.scope, raw_input=PROMPT, link_key=label)
            self.assertTrue(case.observe(turn(label)))
            for _ in range(2):
                message = stop_notice.build_stop_notice("claude", case.payload, env)
                self.assertIn("reply_key", message)
        rows = self.core.reply_traces(**self.scope)
        self.assertEqual([r["status"] for r in rows], ["host-turn"] * 2)
        self.assertEqual([r["text"] for r in rows], [ANSWER] * 2)
        self.assertEqual(len({r["observed_input_id"] for r in rows}), 2)

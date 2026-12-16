#!/usr/bin/env python3
"""The native runner keeps a Stop observation and its host projection together."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest


SHARED = Path(__file__).resolve().parent
sys.path.insert(0, str(SHARED))
import stop_hook_testing as evidence
import test_stop_notice as notice_tests
RUNNER = SHARED / "hook_profile_gate.py"
STOP_SCRIPT = SHARED / "claude_stop_verification_hook.py"
ANSWER = "Plain answer without a completion block."
SESSION = "handoff-fixture"
# A standalone probe represents an independently invoked hook, never an installed Stop subscriber.
PROBE = ("import json, os; print(json.dumps({'continue': True, 'decision': 'block', "
         "'reason': 'after stop', 'systemMessage': os.environ.get('GHOST_ALICE_STOP_NOTICE_FILE', 'unset')}))")


class StopNoticeHandoffTests(unittest.TestCase):
    def run_hook(self, home, hook_id, command, *, event="Stop", platform="codex", answer=ANSWER, inherited=None, ledger=None):
        wrapped = base64.urlsafe_b64encode(command.encode()).decode()
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("GHOST_ALICE_") and key not in {"CODEX_THREAD_ID", "CLAUDE_CODE_ENTRYPOINT"}}
        env.update(ledger or {})
        env.update(HOME=str(home), USERPROFILE=str(home), GHOST_ALICE_PLATFORM=platform)
        if inherited is not None:
            env["GHOST_ALICE_STOP_NOTICE_FILE"] = inherited
        result = subprocess.run(
            [sys.executable, "-B", str(RUNNER), "run", hook_id, platform, wrapped],
            input=json.dumps({"session_id": SESSION, "hook_event_name": event, "last_assistant_message": answer}),
            text=True, capture_output=True, env=env, check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def core(self, home, platform='codex', **options):
        command = f"{sys.executable.replace(chr(92), '/')} -B {shlex.quote(str(STOP_SCRIPT))} --platform {platform}"
        return self.run_hook(home, "completion", command, platform=platform, **options)

    @staticmethod
    def log(home, platform='codex'):
        return home / '.ghost-alice/session-logs' / platform / SESSION / 'strict-hook-output.jsonl'

    def observations(self, home, platform='codex'):
        rows = [json.loads(line) for line in self.log(home, platform).read_text(encoding='utf-8').splitlines()]
        return [(json.loads(row['stdout'])['stop_notice'], json.loads(row['user_surface_output']))
                for row in rows if row['hook_id'] == 'completion' and row['event'] == 'Stop']

    def test_delayed_reader_sees_the_result_of_each_call_with_the_actual_host_output(self):
        for platform in ('claude', 'codex'):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                env = {}
                source = evidence.review_format_fixture(home, platform, ANSWER, env, session_id=SESSION)
                first = self.core(home, platform, ledger=env)
                source.write_bytes(b'changed')
                second = self.core(home, platform, ledger=env)
                third = self.core(home, platform, ledger=env, answer=ANSWER + ' New claim.')
                observations = self.observations(home, platform)
                self.assertEqual([host for _, host in observations], [first, second, third])
                records = [notice for notice, _ in observations]
                self.assertEqual([m['state'] for m in records], ['quiet', 'quiet', 'notice'])
                self.assertEqual({m['body_digest'] for m in records[:2]}, {'sha256:' + hashlib.sha256(ANSWER.encode()).hexdigest()})
                for field in ('input_event_id', 'registration_sequence', 'response_reference'):
                    self.assertTrue(records[0][field])
                    self.assertEqual({m[field] for m in records[:2]}, {records[0][field]})
                self.assertEqual(len({m['observation_id'] for m in records}), 3)
                self.assertNotIn('systemMessage', first)
                self.assertEqual(first, second)
                self.assertEqual(records[2]['issues'][0]['code'], 'response-assessment-required')
                self.assertEqual(records[2]['text'], third['systemMessage'])
                for _, host in observations:
                    self.assertTrue(host['continue'])
                    self.assertLessEqual(host.keys(), {'continue', 'systemMessage'})
                self.assertFalse(self.log(home, platform).with_name('stop-notice.json').exists())

    def test_independent_hooks_never_compute_or_inherit_a_stop_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            stale = self.log(home).with_name('stop-notice.json')
            stale.parent.mkdir(parents=True)
            stale.write_bytes(b'prior observation')
            command = f"{sys.executable.replace(chr(92), '/')} -c {shlex.quote(PROBE)}"
            for event in ('Stop', 'PreToolUse'):
                host = self.run_hook(home, 'after-stop', command, event=event, inherited=str(stale))
                self.assertEqual(host['systemMessage'].splitlines()[0], 'unset')
                self.assertNotIn('decision', host)
                self.assertEqual(stale.read_bytes(), b'prior observation')
            self.assertEqual(self.observations(home), [])
            self.core(home, inherited=str(stale))
            self.assertEqual(stale.read_bytes(), b'prior observation')
            self.assertEqual(len(self.observations(home)), 1)

    def test_unencodable_answer_retains_a_diagnostic_without_exposing_the_body(self):
        answer = notice_tests.PARTIAL.replace('the checker is not installed', 'pending \ud800')
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            host = self.core(home, answer=answer)
            [(message, output)] = self.observations(home)
            self.assertEqual(host, output)
            self.assertTrue(host['continue'])
            self.assertEqual(host['systemMessage'], message['text'])
            self.assertIsNone(message['body_digest'])
            self.assertIsNone(message['control'])
            self.assertEqual(message['issues'][0]['code'], 'response-unbound')
            self.assertIn('UTF-8', message['issues'][0]['detail'])
            self.assertNotIn('\ud800', json.dumps(message, ensure_ascii=False))

    def test_log_failure_never_suppresses_an_observed_notice_or_blocks_the_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.log(home).mkdir(parents=True)
            host = self.core(home, answer=notice_tests.COMPLETE)
            self.assertTrue(host['continue'])
            self.assertIn('Ghost-ALICE Stop notice:', host['systemMessage'])
            self.assertNotIn('decision', host)
            self.assertFalse(self.log(home).with_name('stop-notice.json').exists())


if __name__ == "__main__":
    unittest.main()

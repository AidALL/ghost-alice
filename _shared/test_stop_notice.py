#!/usr/bin/env python3
"""Check Stop results, notice text and explicit standalone exports."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import stop_hook_testing as evidence
from stop_hook_testing import HOOK, assert_stop_observation

NOTICE_FILE = "GHOST_ALICE_STOP_NOTICE_FILE"
# The test writes source labels as the response model's origin claims, not as sender authentication.
COMPLETE = """Result: the report is ready.

[completion-check]
- acceptance-criteria:
  - c1: the report is generated [source: user-said]
  - c2: the report is checked [source: user-said]
- claim-evidence-map:
  - claim: the report was generated
    criterion: c1
    evidence: report.txt exists
    verdict: pass
  - claim: the report was checked
    criterion: c2
    evidence: check.py exited 0
    verdict: pass
- unverified:
  - none
- evidence: report.txt and the check.py output
"""
PARTIAL = """Result: the report is generated; its check waits for the checker.

[partial-check]
- scope: partial
- acceptance-criteria:
  - c1: the report is generated [source: user-said]
  - c2: the report is checked [source: user-said]
- claim-evidence-map:
  - claim: the report was generated
    criterion: c1
    evidence: report.txt exists
    verdict: pass
- unverified:
  - c2: the checker is not installed
- evidence: report.txt
"""


def declared(control="active", criterion="c2"):
    return {"schema_version": "declared-remaining-work.v1", "control": control, "items": [{
        "criterion_refs": [{"work_unit_id": "first", "contract_revision": 1, "criterion_id": criterion}],
        "reason": "the summary still needs the reviewer's numbers",
        "next_information": "Ask the reviewer for the final numbers.",
        "prerequisite": "missing", "source_refs": []}]}


class StopNoticeCase(unittest.TestCase):
    def stop(self, text, root, *, ledger=True, notice_file=None, new_input=None, **fixture):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("GHOST_ALICE_") and key not in {"CODEX_THREAD_ID", "CLAUDE_CODE_ENTRYPOINT"}}
        if ledger:
            evidence.review_format_fixture(root, "codex", text, env, link_key="first-turn", **fixture)
        if new_input is not None:
            # Another input is recorded through the intake hook path after the route was registered; the route still
            # answers the input that the response model named when it registered the route.
            import test_response_route as fixtures
            fixtures.ledger.record_turn(root=root / "ledger", platform="codex", session_id="fixture-stop",
                                        raw_input=new_input, recording_path="hook")
        if notice_file is not None:
            env[NOTICE_FILE] = str(notice_file)
        result = subprocess.run([sys.executable, "-B", str(HOOK), "--platform", "codex"],
            input=json.dumps({"session_id": "fixture-stop", "last_assistant_message": text, "turn_id": "first-turn"}),
            text=True, capture_output=True, check=True, env=env)
        return json.loads(result.stdout)

    def run_stop(self, text, **options):
        with tempfile.TemporaryDirectory() as temporary:
            return self.stop(text, Path(temporary), **options)

    def lines(self, payload):
        return payload["systemMessage"].splitlines()


class StopNoticeMessageTests(StopNoticeCase):
    def test_selection_read_error_does_not_discard_or_overstate_the_recorded_input(self):
        import ledger_access
        import stop_notice
        payload = dict(session_id='fixture-stop', last_assistant_message='A routine explanation.')
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(HOME=tmp, USERPROFILE=tmp)
            evidence.review_format_fixture(Path(tmp), 'codex', payload['last_assistant_message'], env,
                                           record_review=False, declared_remaining_work=declared(criterion='c1'))
            original = stop_notice.build_stop_notice('codex', payload, env)
            with patch.object(ledger_access.load_ledger(), 'read_response_selection',
                              side_effect=ValueError('unreadable selection')):
                damaged = stop_notice.build_stop_notice('codex', payload, env)
                completion = stop_notice.build_stop_notice('codex', dict(payload, last_assistant_message=COMPLETE), env)
        self.assertTrue(original['input_event_id'])
        self.assertTrue(original['remaining_work']['items'])
        self.assertEqual(damaged['input_event_id'], original['input_event_id'])
        self.assertEqual(damaged['context_status'], 'unavailable')
        self.assertIsNone(damaged['registration_sequence'])
        self.assertEqual(damaged['remaining_work'], dict(declared=False, route_binding='missing'))
        self.assertNotIn('unreadable selection', json.dumps(damaged))
        self.assertEqual([item['code'] for item in completion['issues']], ['assessment-unavailable'])
        self.assertNotIn('no current response route is registered', completion['text'])

    def test_losing_a_file_cannot_erase_or_reclassify_a_recorded_rejection(self):
        import stop_notice
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(HOME=tmp, USERPROFILE=tmp)
            path = evidence.review_format_fixture(Path(tmp), 'codex', COMPLETE, env,
                review_verdict='unsupported', claim_verdicts=['supported', 'unsupported'])
            payload = dict(session_id='fixture-stop', last_assistant_message=COMPLETE)
            original = stop_notice.build_stop_notice('codex', payload, env)
            path.unlink()
            missing = stop_notice.build_stop_notice('codex', payload, env)
        self.assertEqual([item['code'] for item in original['issues']], ['response-unsupported'])
        self.assertTrue(original['unsupported_claims'])
        self.assertEqual(missing, original)

    def test_no_record_and_unreadable_ledger_are_distinct_even_without_display_items(self):
        import stop_notice
        payload = dict(session_id='fixture-stop', last_assistant_message='A routine explanation.')
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(HOME=tmp, USERPROFILE=tmp)
            evidence.review_format_fixture(Path(tmp), 'codex', 'A routine explanation.', env, record_review=False)
            normal = stop_notice.build_stop_notice('codex', payload, env)
            with patch('ledger_access.coordinates', side_effect=OSError('lookup failed')):
                failed = stop_notice.build_stop_notice('codex', payload, env)
        self.assertEqual(normal['context_status'], 'available')
        self.assertEqual(failed['context_status'], 'unavailable')
        for message in (normal, failed):
            self.assertIsNone(message['response_reference'])
            self.assertEqual(message['state'], 'quiet')
        self.assertIsNone(failed['registration_sequence'])

    def test_late_codex_stop_cannot_take_another_turns_review_or_declaration(self):
        import stop_notice
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(HOME=tmp, USERPROFILE=tmp)
            text = 'The result is unchanged.'
            evidence.review_format_fixture(Path(tmp), 'codex', text, env, link_key='turn-22',
                                           declared_remaining_work=declared(criterion='c1'))
            hook = dict(session_id='fixture-stop', last_assistant_message=text)
            current = stop_notice.build_stop_notice('codex', dict(hook, turn_id='turn-22'), env)
            self.assertEqual(current['comparison_scope'], 'turn')
            self.assertTrue(current['response_reference'])
            self.assertTrue(current['remaining_work']['items'])
            for turn in ('turn-21', None):
                with self.subTest(turn=turn):
                    late = stop_notice.build_stop_notice('codex', dict(hook, turn_id=turn), env)
                    self.assertEqual(late['context_status'], 'unavailable')
                    self.assertIsNone(late['comparison_scope'])
                    self.assertFalse(late['remaining_work']['declared'])
                    for field in ('input_event_id', 'registration_sequence', 'response_reference'):
                        self.assertIsNone(late[field])

    def test_new_intake_leaves_the_rejection_on_the_question_the_model_answered(self):
        import stop_notice
        import test_response_route as fixtures
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(HOME=tmp, USERPROFILE=tmp)
            text = 'The earlier answer.'
            evidence.review_format_fixture(Path(tmp), 'claude', text, env, review_verdict='unsupported',
                                           declared_remaining_work=declared(criterion='c1'))
            coords = dict(root=Path(tmp) / 'ledger', platform='claude', session_id='fixture-stop')
            question = fixtures.ledger.read_session_state(**coords)['answered_input_event_id']
            hook = dict(session_id='fixture-stop', last_assistant_message=text)
            current = stop_notice.build_stop_notice('claude', hook, env)
            self.assertNotIn('earlier input', current['text'])
            fixtures.ledger.record_turn(**coords, raw_input='A later question.', recording_path='hook')
            before = fixtures.ledger.read_session_state(**coords)
            self.assertNotEqual(before['latest_input_event_id'], question)
            self.assertEqual(before['answered_input_event_id'], question)
            older = stop_notice.build_stop_notice('claude', hook, env)
            self.assertEqual(older['input_event_id'], question)
            self.assertEqual(older['comparison_scope'], 'input')
            self.assertEqual(older['response_reference'], current['response_reference'])
            self.assertTrue(older['text'].startswith('Ghost-ALICE Stop notice: '))
            self.assertIn('earlier input', older['text'])
            self.assertIn('turn unconfirmed', older['text'])
            self.assertIn('the recorded review does not confirm support for the matching draft', older['text'])
            self.assertNotIn('this answer', older['text'])
            self.assertEqual([item['code'] for item in older['issues']], ['response-unsupported'])
            for body in ('Different.', None):
                other = stop_notice.build_stop_notice('claude', dict(hook, last_assistant_message=body), env)
                self.assertEqual(other['state'], 'quiet')
                self.assertIsNone(other['input_event_id'])
                self.assertIsNone(other['response_reference'])
                self.assertFalse(other['remaining_work']['declared'])
            self.assertEqual(fixtures.ledger.read_session_state(**coords), before)

    def test_missing_stop_text_never_opens_history_or_attaches_a_review(self):
        import stop_notice
        for platform, turn in (('claude', None), ('codex', 'turn')):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as tmp:
                env = dict(HOME=tmp, USERPROFILE=tmp)
                evidence.review_format_fixture(Path(tmp), platform, PARTIAL, env, link_key=turn,
                                               declared_remaining_work=declared())
                transcript = Path(tmp) / 'conversation.jsonl'
                hook = dict(session_id='fixture-stop', turn_id=turn, transcript_path=str(transcript))
                if platform == 'claude':
                    hook.update(last_assistant_message=' \t', prompt_response=42)
                original_open = Path.open

                def guard(path, *args, **kwargs):
                    self.assertNotEqual(path, transcript, 'Stop tried to read an answer from history')
                    return original_open(path, *args, **kwargs)

                with patch.object(Path, 'open', guard):
                    notice = stop_notice.build_stop_notice(platform, hook, env)
                for field in ('body_digest', 'response_reference', 'claims', 'control'):
                    self.assertIsNone(notice[field])
                self.assertEqual(notice['issues'], [])
                self.assertEqual(notice['unresolved_criteria'], [])
                self.assertTrue(notice['remaining_work']['items'])

    def test_decoder_limit_json_cli_returns_continue_without_creating_completion_evidence(self):
        for raw in ('[' * 5000 + '0' + ']' * 5000, '{"number":' + '1' * 5000 + '}'):
            with self.subTest(raw=raw[:20]), tempfile.TemporaryDirectory() as temporary:
                env = dict(HOME=temporary, USERPROFILE=temporary, PATH=os.environ.get('PATH', ''))
                result = subprocess.run([sys.executable, '-B', str(HOOK), '--platform', 'codex'],
                    input=raw.encode(), capture_output=True, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, b'')
                payload = json.loads(result.stdout.decode('utf-8'))
                self.assertTrue(payload['continue'])
                self.assertIsNone(payload['stop_notice']['claims'])
                self.assertIsNone(payload['stop_notice']['input_event_id'])
                self.assertFalse((Path(temporary) / '.ghost-alice').exists())

    def test_unencodable_answer_cli_keeps_valid_remaining_work_without_projecting_answer(self):
        for text in ('Answer: \ud800', PARTIAL.replace('the checker is not installed', 'pending \ud800')):
            with self.subTest(text=ascii(text)), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                env = dict(HOME=temporary, USERPROFILE=temporary, PATH=os.environ.get('PATH', ''))
                evidence.review_format_fixture(root, 'codex', PARTIAL, env, declared_remaining_work=declared())
                path = root / 'notice.json'
                env[NOTICE_FILE] = str(path)
                result = subprocess.run([sys.executable, '-B', str(HOOK), '--platform', 'codex'],
                    input=json.dumps(dict(session_id='fixture-stop', last_assistant_message=text)).encode(),
                    capture_output=True, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, b'')
                payload = json.loads(result.stdout.decode('utf-8'))
                self.assertTrue(payload['continue'])
                message = payload['stop_notice']
                self.assertEqual(message['state'], 'notice')
                self.assertIsNone(message['body_digest'])
                self.assertIsNone(message['control'])
                self.assertIsNone(message['claims'])
                self.assertEqual(message['unresolved_criteria'], [])
                self.assertEqual(message['issues'][0]['code'], 'response-unbound')
                self.assertIn('UTF-8', message['issues'][0]['detail'])
                self.assertTrue(message['remaining_work']['items'])
                self.assertEqual(json.loads(path.read_text(encoding='utf-8')), message)
                self.assertNotIn('\ud800', json.dumps(message, ensure_ascii=False))
                self.assertNotIn('\ud800', payload['systemMessage'])

    def test_native_session_reads_every_host_session_key_and_no_environment(self):
        import stop_notice
        self.assertEqual(stop_notice.native_session({"conversation_id": "c-1"}), "c-1")
        self.assertEqual(stop_notice.native_session({"threadId": "t-1"}), "t-1")
        self.assertEqual(stop_notice.native_session({"session_id": " "}), "")
        self.assertEqual(stop_notice.native_session({}), "")

    def test_supported_completion_with_an_empty_declaration_is_quiet(self):
        payload = self.run_stop(COMPLETE)
        assert_stop_observation(self, payload)
        message = payload["stop_notice"]
        self.assertEqual(message["state"], "quiet")
        self.assertEqual(message["text"], "")
        self.assertEqual(message["control"], "completion-check")
        self.assertEqual(message["claims"], {"reviewed": 2, "supported": 2})
        self.assertEqual(message["remaining_work"], dict(declared=True, control="active", items=[]))
        self.assertNotIn("systemMessage", payload)
        self.assertEqual(message["body_digest"], "sha256:" + hashlib.sha256(COMPLETE.encode()).hexdigest())

    def test_unsupported_claim_is_named_with_its_criterion(self):
        payload = self.run_stop(COMPLETE, claim_verdicts=["supported", "unsupported"])
        message = payload["stop_notice"]
        self.assertEqual(message["state"], "notice")
        self.assertEqual(message["remaining_work"], dict(declared=True, control="active", items=[]))
        self.assertEqual(payload["systemMessage"], message["text"])
        self.assertEqual(message["unsupported_claims"], [{"criteria": ["c2"], "claim": "the report was checked"}])
        self.assertEqual(self.lines(payload), [
            "Ghost-ALICE Stop notice: the recorded review does not support 1 of 2 claims.",
            "- Not supported (criterion c2): the report was checked",
            "- The response model declared that no follow-up is needed in a later call.",
        ])

    def test_partial_completion_on_an_undeclared_stored_route_still_lists_unresolved_criteria(self):
        import stop_notice
        route = dict(status="ready", selected_criteria=[dict(criterion_id="c2")])
        work = stop_notice._remaining_work(dict(response_route=route, completion_route=dict(route_binding="current")))
        self.assertEqual(work, {"declared": False})
        message = dict(claims=None, unsupported_claims=[], issues=[], remaining_work=work,
                       unresolved_criteria=[dict(criterion="c2", reason="the checker is not installed")])
        self.assertEqual(stop_notice.render(message).splitlines(), [
            "Ghost-ALICE Stop notice: partial completion with 1 unresolved criterion.",
            "- Unresolved (criterion c2): the checker is not installed",
        ])

    def test_declared_remaining_work_is_listed_as_declared(self):
        payload = self.run_stop(COMPLETE, declared_remaining_work=declared())
        assert_stop_observation(self, payload)
        work = payload["stop_notice"]["remaining_work"]
        self.assertEqual((work["declared"], work["control"]), (True, "active"))
        self.assertEqual(work["items"], [{"criteria": ["c2"], "reason": "the summary still needs the reviewer's numbers",
            "next_information": "Ask the reviewer for the final numbers.", "prerequisite": "missing"}])
        self.assertEqual(self.lines(payload), [
            "Ghost-ALICE Stop notice: 1 remaining work item the response model declared.",
            "- Remaining work the response model declared (criterion c2): the summary still needs the reviewer's numbers",
            "  Next needed information: Ask the reviewer for the final numbers.",
            "  Prerequisite: not available yet",
        ])

    def test_model_reported_human_stop_is_attributed_to_the_response_model(self):
        payload = self.run_stop(COMPLETE, declared_remaining_work=declared("model-reported-human-stop"))
        self.assertEqual(payload["stop_notice"]["remaining_work"]["control"], "model-reported-human-stop")
        self.assertEqual(self.lines(payload)[1:], [
            "- Remaining work the response model declared, the response model reports the human user's stop instruction (criterion c2): the summary still needs the reviewer's numbers",
            "  Next needed information: Ask the reviewer for the final numbers.",
        ])

    def test_a_row_on_hold_names_why(self):
        import stop_notice
        work = dict(declared=True, control="active", items=[dict(criteria=["c2"], reason="the numbers come from the report",
            next_information="Check the report again.", prerequisite="ready", source_issue="source-changed")])
        message = dict(claims=None, unsupported_claims=[], issues=[], unresolved_criteria=[], remaining_work=work)
        self.assertEqual(stop_notice.render(message).splitlines(), [
            "Ghost-ALICE Stop notice: 1 remaining work item the response model declared.",
            "- Remaining work the response model declared (criterion c2): the numbers come from the report",
            "  Next needed information: Check the report again.",
            "  On hold: its original source changed",
        ])

    def test_a_row_the_route_holds_carries_its_source_issue(self):
        import stop_notice
        route = dict(status="ready", declared_remaining_work=declared(), declared_remaining_work_issues=[
            dict(pointer="/declared_remaining_work/items/0", issue="source-changed")])
        work = stop_notice._remaining_work(dict(response_route=route, completion_route=dict(route_binding="current")))
        self.assertEqual([item.get("source_issue") for item in work["items"]], ["source-changed"])

    def test_legacy_issue_coordinates_map_once_to_the_correct_declared_row(self):
        import copy
        import stop_notice
        from response_route import RouteSchemaError
        current = declared(criterion='c1')
        current['items'] += declared(criterion='c2')['items']
        legacy = copy.deepcopy(current)
        legacy['schema_version'] = 'continuation-feedback.v1'
        legacy['required_unprocessed'] = legacy.pop('items')
        route = dict(status='ready', declared_remaining_work=current, continuation_feedback=legacy,
            declared_remaining_work_issues=[dict(pointer='/declared_remaining_work/items/1', issue='source-changed')],
            continuation_feedback_issues=[dict(pointer='/continuation_feedback/required_unprocessed/1', issue='source-changed')])
        context = dict(response_route=route, completion_route=dict(route_binding='current'))
        work = stop_notice._remaining_work(context)
        self.assertEqual([row.get('source_issue') for row in work['items']], [None, 'source-changed'])
        self.assertEqual([row['criteria'] for row in work['items']], [['c1'], ['c2']])
        route['continuation_feedback_issues'][0]['issue'] = 'source-unavailable'
        with self.assertRaises(RouteSchemaError):
            stop_notice._remaining_work(context)

    def test_an_empty_declaration_preserves_the_unresolved_criterion(self):
        payload = self.run_stop(PARTIAL, declared_remaining_work=dict(declared(), items=[]))
        assert_stop_observation(self, payload)
        message = payload["stop_notice"]
        self.assertEqual(message["remaining_work"], dict(declared=True, control="active", items=[]))
        self.assertEqual(message["unresolved_criteria"], [{"criterion": "c2", "reason": "the checker is not installed"}])
        self.assertEqual(self.lines(payload), [
            "Ghost-ALICE Stop notice: partial completion with 1 unresolved criterion.",
            "- Unresolved (criterion c2): the checker is not installed",
            "- The response model declared that no follow-up is needed in a later call.",
        ])

    def test_selected_criteria_do_not_extend_the_declared_list(self):
        payload = self.run_stop(PARTIAL, declared_remaining_work=declared(criterion="c1"))
        message = payload["stop_notice"]
        self.assertEqual([row["criteria"] for row in message["remaining_work"]["items"]], [["c1"]])
        self.assertEqual([row["criterion"] for row in message["unresolved_criteria"]], ["c2"])

    def test_unavailable_route_cannot_establish_that_no_work_was_declared(self):
        import stop_notice
        for binding in ('stale', 'invalid', 'missing'):
            with self.subTest(binding=binding):
                route = None if binding == 'missing' else dict(status=binding, declared_remaining_work=declared())
                work = stop_notice._remaining_work(dict(response_route=route, completion_route=dict(route_binding=binding)))
                message = dict(claims=None, unsupported_claims=[], issues=[], remaining_work=work,
                               unresolved_criteria=[dict(criterion='c2', reason='Waiting for the checker.')])
                self.assertEqual(work, dict(declared=False, route_binding=binding))
                self.assertEqual(stop_notice.render(message).splitlines(), [
                    "Ghost-ALICE Stop notice: partial completion with 1 unresolved criterion.",
                    "- Unresolved (criterion c2): Waiting for the checker.",
                ])

    def test_completion_claim_without_a_route_is_an_issue(self):
        payload = self.run_stop(COMPLETE, ledger=False)
        assert_stop_observation(self, payload, issue="route-unavailable", repair_target="response_route")
        self.assertEqual(payload["stop_notice"]["remaining_work"], dict(declared=False, route_binding="missing"))
        self.assertEqual(self.lines(payload), [
            "Ghost-ALICE Stop notice: 1 issue found while checking this answer.",
            "- Issue: no current response route is registered for this answer",
        ])

    def test_unsupported_whole_answer_is_an_issue(self):
        payload = self.run_stop(COMPLETE, review_verdict="unsupported")
        assert_stop_observation(self, payload, issue="response-unsupported")
        self.assertIn("- Issue: the recorded review does not support this answer", self.lines(payload))

    def test_a_claim_naming_two_criteria_counts_once(self):
        two = COMPLETE.replace("  - claim: the report was checked\n    criterion: c2",
                               "  - claim: the report was checked\n    criterion: c1, c2")
        payload = self.run_stop(two, claim_verdicts=["supported", "unsupported", "unsupported"])
        message = payload["stop_notice"]
        self.assertEqual(message["claims"], {"reviewed": 2, "supported": 1})
        self.assertEqual(message["unsupported_claims"], [{"criteria": ["c1", "c2"], "claim": "the report was checked"}])
        self.assertIn("- Not supported (criteria c1, c2): the report was checked", self.lines(payload))

    def test_a_completion_block_without_a_recorded_review_names_the_missing_review(self):
        payload = self.run_stop(COMPLETE, record_review=False)
        assert_stop_observation(self, payload, issue="assessment-required")
        self.assertIn("- Issue: no recorded review covers the claims in the completion block", self.lines(payload))

    def test_an_unsupported_whole_answer_still_names_its_unsupported_claims(self):
        payload = self.run_stop(COMPLETE, review_verdict="unsupported", claim_verdicts=["supported", "unsupported"])
        message = payload["stop_notice"]
        self.assertEqual(message["claims"], {"reviewed": 2, "supported": 1})
        self.assertEqual(message["unsupported_claims"], [{"criteria": ["c2"], "claim": "the report was checked"}])

    def test_a_declaration_in_the_route_for_the_answered_input_is_still_shown_after_a_new_input(self):
        # The new input does not make the route stale; the route still answers the input the response model named.
        payload = self.run_stop("", record_review=False, declared_remaining_work=declared(criterion="c1"),
                                new_input="A new request.")
        message = payload["stop_notice"]
        self.assertEqual((message["state"], message["claims"], message["issues"]), ("notice", None, []))
        self.assertEqual(self.lines(payload), [
            "Ghost-ALICE Stop notice: 1 remaining work item the response model declared.",
            "- Remaining work the response model declared (criterion c1): the summary still needs the reviewer's numbers",
            "  Next needed information: Ask the reviewer for the final numbers.",
            "  Prerequisite: not available yet",
        ])

    def test_issue_lines_name_the_problem_without_the_diagnostic(self):
        import stop_notice
        issues = [dict(code="completion-format", repair_target="completion_metadata",
                       detail="Write verdict: pass or verdict: fail on its own line."),
                  dict(code="route-unavailable", repair_target="response_route",
                       detail="route-unavailable: A recorded review binds this input but not this exact answer. The response model follows it."),
                  dict(code="owner-mismatch", repair_target="completion_metadata", detail="owner-mismatch: Exact native owner is required")]
        message = dict(claims=None, unsupported_claims=[], issues=issues, unresolved_criteria=[], remaining_work=dict(declared=False))
        self.assertEqual(stop_notice.render(message).splitlines(), [
            "Ghost-ALICE Stop notice: 3 issues found while checking this answer.",
            "- Issue: the completion block is missing or malformed",
            "- Issue: the response model's recorded response review covers this input but not this exact answer",
            "- Issue: Core code could not check this answer (owner-mismatch)",
        ])

    def test_empty_answer_with_nothing_declared_is_quiet(self):
        payload = self.run_stop("", ledger=False)
        self.assertEqual(payload["stop_notice"]["state"], "quiet")
        self.assertNotIn("systemMessage", payload)

    def test_an_empty_answer_still_shows_the_declared_remaining_work(self):
        # An empty answer has no claims or block to compare; the declaration in the current route still stands.
        payload = self.run_stop("", record_review=False, declared_remaining_work=declared(criterion="c1"))
        message = payload["stop_notice"]
        self.assertEqual((message["state"], message["claims"], message["issues"]), ("notice", None, []))
        self.assertIsNotNone(message["input_event_id"])
        self.assertEqual(self.lines(payload), [
            "Ghost-ALICE Stop notice: 1 remaining work item the response model declared.",
            "- Remaining work the response model declared (criterion c1): the summary still needs the reviewer's numbers",
            "  Next needed information: Ask the reviewer for the final numbers.",
            "  Prerequisite: not available yet",
        ])


class StopNoticeFileTests(StopNoticeCase):
    def test_file_holds_the_message_the_script_returns(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            notice = root / "session" / "stop-notice.json"
            payload = self.stop(COMPLETE, root, claim_verdicts=["supported", "unsupported"], notice_file=notice)
            self.assertEqual(json.loads(notice.read_text(encoding="utf-8")), payload["stop_notice"])

    def test_the_same_stop_reuses_the_recorded_message(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            notice = root / "stop-notice.json"
            first = self.stop(COMPLETE, root, notice_file=notice)
            written = notice.stat().st_mtime_ns
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith("GHOST_ALICE_") and key not in {"CODEX_THREAD_ID", "CLAUDE_CODE_ENTRYPOINT"}}
            env.update(GHOST_ALICE_CORE_ROOT=str(HOOK.parent.parent), GHOST_ALICE_SESSION_INTENT_ROOT=str(root / "ledger"),
                       GHOST_ALICE_PLATFORM="codex", GHOST_ALICE_SESSION_ID="fixture-stop")
            env[NOTICE_FILE] = str(notice)
            again = json.loads(subprocess.run([sys.executable, "-B", str(HOOK), "--platform", "codex"],
                input=json.dumps({"session_id": "fixture-stop", "turn_id": "first-turn", "last_assistant_message": COMPLETE}),
                text=True, capture_output=True, check=True, env=env).stdout)
            self.assertEqual(notice.stat().st_mtime_ns, written)
            self.assertEqual(again["stop_notice"], first["stop_notice"])

    def test_another_answer_replaces_the_recorded_message(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            notice = root / "stop-notice.json"
            self.stop(COMPLETE, root, notice_file=notice)
            payload = self.stop("A different answer.", root / "second", ledger=False, notice_file=notice)
            recorded = json.loads(notice.read_text(encoding="utf-8"))
            self.assertEqual(recorded["body_digest"], payload["stop_notice"]["body_digest"])
            self.assertEqual(recorded["body_digest"], "sha256:" + hashlib.sha256(b"A different answer.").hexdigest())

    def test_a_changed_message_for_the_same_answer_replaces_the_recorded_one(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            notice = root / "stop-notice.json"
            stale = dict(self.stop(COMPLETE, root, notice_file=notice)["stop_notice"], state="notice", text="older")
            notice.write_text(json.dumps(stale), encoding="utf-8")
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith("GHOST_ALICE_") and key not in {"CODEX_THREAD_ID", "CLAUDE_CODE_ENTRYPOINT"}}
            env.update(GHOST_ALICE_CORE_ROOT=str(HOOK.parent.parent), GHOST_ALICE_SESSION_INTENT_ROOT=str(root / "ledger"),
                       GHOST_ALICE_PLATFORM="codex", GHOST_ALICE_SESSION_ID="fixture-stop")
            env[NOTICE_FILE] = str(notice)
            again = json.loads(subprocess.run([sys.executable, "-B", str(HOOK), "--platform", "codex"],
                input=json.dumps({"session_id": "fixture-stop", "turn_id": "first-turn", "last_assistant_message": COMPLETE}),
                text=True, capture_output=True, check=True, env=env).stdout)
            self.assertEqual(again["stop_notice"]["state"], "quiet")
            self.assertEqual(json.loads(notice.read_text(encoding="utf-8")), again["stop_notice"])

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_a_recorded_message_keeps_the_mode_of_the_file_it_replaces(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            notice = root / "stop-notice.json"
            self.stop(COMPLETE, root, notice_file=notice)
            os.chmod(notice, 0o640)
            payload = self.stop("A different answer.", root / "second", ledger=False, notice_file=notice)
            self.assertEqual(stat.S_IMODE(notice.stat().st_mode), 0o640)
            self.assertEqual(json.loads(notice.read_text(encoding="utf-8")), payload["stop_notice"])

    def test_a_failed_replacement_leaves_no_temporary_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "session"
            (folder / "stop-notice.json").mkdir(parents=True)
            payload = self.stop(COMPLETE, root, notice_file=folder / "stop-notice.json")
            self.assertTrue(payload["stop_notice"]["file_error"])
            self.assertEqual(sorted(path.name for path in folder.iterdir()), ["stop-notice.json"])

    def test_a_file_that_cannot_be_written_keeps_the_notice(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            blocker = root / "not-a-folder"
            blocker.write_text("x", encoding="utf-8")
            payload = self.stop(COMPLETE, root, claim_verdicts=["supported", "unsupported"],
                                notice_file=blocker / "stop-notice.json")
            self.assertEqual(payload["systemMessage"], payload["stop_notice"]["text"])
            self.assertTrue(payload["stop_notice"]["file_error"])


if __name__ == "__main__":
    unittest.main()

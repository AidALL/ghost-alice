"""Core owns native assessment inputs; the Stop script reads only its decisions."""
import hashlib
import completion_assessment
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from completion_check_validator import validate_completion_text
import ledger_access
import native_completion
import test_response_route as fixtures
from stop_hook_testing import assert_stop_observation


# The actual status response rejected by the native Stop hook. This is a
# historical report, not a request to rerun the business checks described here.
REJECTED_STATUS_REPORT = """제가 한 일은 근거 검증·접수·정정 코드 수정과 설치, 그리고 그 오류들의 재발 검사였습니다. 사용자 목적을 받아 Core가 판단하고 다음 업무까지 이어가는 전체 동작을 확인한 것은 아니었습니다. 그 차이를 분명하게 보고하지 않았습니다. 죄송합니다.

실제로 실행한 검사는 다음과 같습니다.

| 검사 | 확인한 내용과 결과 |
|---|---|
| Core 8건 | 근거의 원본·세션 소유권·재사용·정정 조건을 검사했습니다. 통과했습니다. |
| 기록 17건 | 원래 검증 시각 보존, 같은 초에 기록된 근거의 순서 구분, 정정 이력 보존, 영향 없는 항목 유지, 새 근거에 과거 시각을 붙이는 시도 거부 등을 검사했습니다. 통과했습니다. |
| 설치본 1건 | 같은 초에 기록된 근거를 실제 설치본에 접수하고, 격리된 Stop 호출로 최종 적용하는 경로를 검사했습니다. 통과했습니다. |
| 과거 차단 응답 3개 | 설치본 Stop에 재입력했습니다. 세 응답 모두 `route-unavailable`로 차단됐습니다. 필요한 경로 등록을 먼저 요구하는지 확인했을 뿐, 정상 보고가 끝까지 통과한 검사가 아닙니다. |
| 문구·문서 검사 | 행동 주체를 명시했는지, 안내 문구와 문서·다이어그램이 맞는지 검사했습니다. 마지막 수정은 주로 문구·주석 변경이며 실행 로직은 그대로였습니다. |

앞의 검사들은 [실행 기록](/tmp/ghost-alice-test-evidence/final-verification.json), 차단 응답 결과는 [재생 기록](/tmp/ghost-alice-test-evidence/replay.json)에 남아 있습니다.

핵심 코드도 수정했습니다. Core 평가 결과에 따라 조건을 적용하도록 연결했고, 부분 완료와 실패 보고를 구분했으며, 정정 시 원본과 영향 없는 항목을 보존하도록 했습니다. 정밀한 타임스탬프 대신 인증된 기록 순서로 구분하는 수정도 설치했습니다.

하지만 제가 작업을 개별 접수·차단 오류의 수정에 집중하면서, 그 검사 결과를 전체 작동 수준으로 확대해 보고했습니다. 현재 도달한 곳은 ‘검증·기록·적용 기능을 수정하고 해당 사례를 확인한 단계’입니다. 사용자께서 요구한 ‘목적에 맞는 판단과 자동 후속 수행이 함께 돌아가는 단계’까지 해결했다는 결과는 내놓지 못했습니다.

[io-trace]
- commands-run: 기존 검사·설치 기록 읽기. 검사 재실행과 파일 수정 없음.
- subagents: 기존 근거의 검사 범위 대조; 추가 도구 호출 없음."""


class HistoricalResponseReviewTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ResponseRouteTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.event = self.fixture.intake()
        fixtures.ledger.record_turn(**self.fixture.coords,
            expected_input_event_id=self.fixture.event, intent_delta={'acceptance_criteria': [
                self.fixture.criterion(summary='Report the existing Core checks and their limits.')]})
        self.fixture.record()
        self.source = dict(GHOST_ALICE_CORE_ROOT=str(fixtures.ROOT),
            GHOST_ALICE_SESSION_INTENT_ROOT=str(self.fixture.root),
            GHOST_ALICE_PLATFORM='codex', GHOST_ALICE_SESSION_ID='current', CODEX_THREAD_ID='current')
        self.api = completion_assessment
        self.time = '2026-10-10T20:47:11+00:00'
        self.observation = Path(self.fixture.tmp.name) / 'original-observation.json'
        self.observation.write_text(json.dumps(dict(core_cases=8, record_cases=17,
            installed_case='the isolated Stop observation passed',
            replay=['route-unavailable'] * 3, real_business_continuation='not observed')))
        self.proof = '\n'.join(['[completion-check]', '- acceptance-criteria:',
            '  - AC1: Report the existing Core checks and their limits. [source: user-said]',
            '- claim-evidence-map:', '  - claim: Existing tests cover recording, not complete business continuation.',
            '    criterion: AC1', '    evidence: ' + str(self.observation), '    verdict: pass',
            '- unverified:', '  - none', '- evidence: ' + str(self.observation)])
        self.original = self.api.prepare_assessment(self.source, proof=self.proof,
            verified_at=self.time, source_paths=[str(self.observation)])
        self.api.record_assessment(self.source, self.original['candidate_reference'],
            self.judgments(self.original))
        self.explanation_route()

    def explanation_route(self):
        route = self.fixture.candidate()
        self.fixture.record(route)

    def judgments(self, candidate):
        return [dict(binding_id=b['binding_id'], verdict='supported',
            source_ids=[candidate['sources'][0]['source_id']],
            rationale='Retain the recorded original scope; this fixture tests authentication, not semantic inference.')
            for b in candidate['bindings']]

    def review_report(self, *, verdict='supported'):
        try:
            candidate = self.api.prepare_assessment(self.source, proof=self.proof,
                verified_at=self.time, source_paths=[],
                reuse_candidate=self.original['candidate_reference'], response_text=REJECTED_STATUS_REPORT)
        except self.api.CompletionAssessmentError as exc:
            self.fail(f'An original-backed explanation cannot be reviewed without repeating its proof block: {exc}')
        receipt = self.api.record_assessment(self.source, candidate['candidate_reference'], self.judgments(candidate),
            response_judgment=dict(binding_id=candidate['response_binding']['binding_id'], verdict=verdict,
                source_ids=[candidate['sources'][0]['source_id']],
                rationale='The report retains original scope/time and makes no new completion claim.'))
        return candidate, receipt['response_reference']

    def assess(self, body=REJECTED_STATUS_REPORT):
        return native_completion.assess_native_completion(self.source, text=body)

    def assert_draft_reference(self, body, reference):
        result = self.assess(body)
        self.assertIsNone(result['body_issue'])
        self.assertEqual(result['response_reference'], reference)

    def assert_draft_issue(self, body, code):
        result = self.assess(body)
        self.assertEqual((result['body_issue'] or '').partition(':')[0], code)
        return result

    def run_stop(self, body):
        hook = Path(__file__).parent / 'claude_stop_verification_hook.py'
        home = self.fixture.tmp.name
        env = {k: v for k, v in os.environ.items() if k.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC'}}
        env.update(self.source, HOME=home, USERPROFILE=home, TMPDIR=home, TEMP=home, TMP=home, PYTHONUTF8='1')
        result = subprocess.run([sys.executable, '-B', str(hook), '--platform', 'codex'],
            input=json.dumps(dict(session_id='current', last_assistant_message=body)),
            encoding='utf-8', capture_output=True, check=True, env=env, cwd=home)
        return json.loads(result.stdout)

    def test_stop_records_the_delivered_text_without_inheriting_either_draft_verdict(self):
        for verdict in ('supported', 'unsupported'):
            with self.subTest(verdict=verdict):
                body = f'Report "{verdict}"\r\n\r\n~~~text\r\n    output \r\n~~~\r\nDone.'
                _, reference = self.review_explanation(body, verdict=verdict)
                self.assertEqual(self.assess(body)['response_reference'], reference)
                stopped = self.run_stop(body)
                assert_stop_observation(self, stopped)
                notice = stopped['stop_notice']
                self.assertEqual(notice['state'], 'quiet')
                self.assertEqual(notice['input_event_id'], self.fixture.event)
                self.assertIsNone(notice['response_reference'])
                self.assertEqual(notice['remaining_work'], dict(declared=True, control='active', items=[]))
                self.assertEqual(notice['body_digest'], 'sha256:' + hashlib.sha256(body.encode()).hexdigest())
                reply = self.api.read_reply(self.source, notice['reply_key'])
                self.assertEqual(reply['text'], body)
                self.assertEqual(reply['review_status'], 'unreviewed')
                self.assertEqual(reply['reviews'], [])

    def test_actual_report_reuses_review_without_new_completion(self):
        self.assert_draft_reference(REJECTED_STATUS_REPORT, None)
        before = fixtures.ledger.read_session_state(**self.fixture.coords)['acceptance_criteria']
        reviewed, reference = self.review_report()
        result = self.assess()
        self.assertIsNone(result['body_issue'])
        self.assertEqual(result['response_reference'], reference)
        self.assertEqual(result['validation_text'], REJECTED_STATUS_REPORT)
        self.assertEqual(fixtures.ledger.read_session_state(**self.fixture.coords)['acceptance_criteria'], before)
        self.assertEqual(reviewed['verified_at'], self.time)
        self.assertEqual(reviewed['sources'], self.original['sources'])

    def test_report_review_cannot_cover_changed_body_or_another_input(self):
        _, first = self.review_report()
        changed = REJECTED_STATUS_REPORT + '\n\n방금 새 작업까지 모두 완료했습니다.'
        self.assert_draft_reference(changed, None)
        self.fixture.event = self.fixture.intake('A different status question')
        self.explanation_route()
        self.assert_draft_reference(REJECTED_STATUS_REPORT, None)
        _, second = self.review_report()
        self.assertNotEqual(first, second)
        self.assert_draft_reference(REJECTED_STATUS_REPORT, second)

    def review_explanation(self, text, *, verdict='supported'):
        candidate = self.api.prepare_response_review(self.source, response_text=text,
            source_paths=[str(self.observation)], claim_statements=[text])
        receipt = self.api.record_response_review(self.source, candidate['candidate_reference'],
            dict(claims=self.judgments(candidate), response=dict(
                binding_id=candidate['response_binding']['binding_id'], verdict=verdict,
                source_ids=[candidate['sources'][0]['source_id']], rationale='The observation supports the report.')))
        return candidate['candidate_reference'], receipt['response_reference']

    def update_criteria(self, *criteria):
        fixtures.ledger.record_turn(**self.fixture.coords, expected_input_event_id=self.fixture.event,
            intent_delta={'acceptance_criteria': list(criteria)})

    def test_unreadable_selection_preserves_the_explanation_review_for_the_current_input(self):
        text = 'The source records an isolated Stop observation.'
        ledger, _, _ = ledger_access.coordinates(self.source)
        unreadable = patch.object(ledger, 'read_response_selection', side_effect=ValueError('invalid registration'))
        with unreadable:
            self.assertIsNone(native_completion.assess_native_completion(self.source, text=text)['body_issue'])
        self.review_explanation(text, verdict='unsupported')
        with unreadable:
            assessed = native_completion.assess_native_completion(self.source, text=text)
        self.assertEqual(assessed['input_event_id'], self.fixture.event)
        self.assertIsNone(assessed['response_route'])
        self.assertIn('review-selection-unavailable:', assessed['body_issue'] or '')

    def test_draft_lookup_names_the_withdrawn_criterion_for_the_same_reviewed_text(self):
        source_report = 'The replay covers four earlier Stop responses.'
        _, direct = self.review_explanation(source_report)
        _, reused = self.review_report()
        criterion = self.fixture.criterion(summary='Report the existing Core checks and their limits.')
        self.update_criteria(dict(criterion, selectable=False))
        for body in (source_report + '\n', REJECTED_STATUS_REPORT):
            with self.subTest(body=body[:20]):
                issue = self.assert_draft_issue(body, 'review-criterion-withdrawn')['body_issue']
                self.assertIn('AC1', issue)
                self.assertIn('first, revision 1', issue)
                self.assertIn('no longer selectable', issue)
        self.update_criteria(criterion)
        self.assert_draft_reference(source_report, direct)
        self.assert_draft_reference(REJECTED_STATUS_REPORT, reused)

    def test_same_text_uses_the_current_selection_and_reports_an_unmatched_selection(self):
        text = 'Four earlier Stop responses were replayed.'
        _, first = self.review_explanation(text)
        self.update_criteria(self.fixture.criterion('second'), self.fixture.criterion('third'))
        self.fixture.record(self.fixture.candidate(units=('second',)))
        _, second = self.review_explanation(text)
        self.assertNotEqual(first, second)
        for unit, reference in (('first', first), ('second', second)):
            self.fixture.record(self.fixture.candidate(units=(unit,)))
            self.assert_draft_reference(text, reference)
        self.fixture.record(self.fixture.candidate(units=('third',)))
        issue = self.assert_draft_issue(text, 'review-selection-unavailable')['body_issue']
        self.assertIn('cannot be applied to the current selection', issue)

    def test_another_draft_does_not_require_a_review_or_lend_its_verdict(self):
        old = 'The first report lists four checks.\nOne used the installed copy.'
        current = 'The second report lists five checks.'
        self.review_explanation(old)
        self.review_explanation(old.replace('\n', '\t\n'), verdict='unsupported')
        self.update_criteria(self.fixture.criterion('second'))
        self.fixture.record(self.fixture.candidate(units=('second',)))
        self.assert_draft_issue(old, 'review-selection-unavailable')
        _, reference = self.review_explanation(current)
        self.assert_draft_reference(current, reference)
        for body in (old, old.replace('\n', '\t\n'), old.replace('\n', '\r\n'), 'Another report.'):
            with self.subTest(body=body):
                self.assert_draft_reference(body, None)

    def test_draft_lookup_preserves_code_markdown_and_quoted_text_in_a_reviewed_answer(self):
        text = 'Report "4"\nNext line.\n\n~~~text\n    output \n~~~\nDone.'
        _, reference = self.review_explanation(text)
        delivered = text.replace('\n', '\r\n')
        result = self.assess(delivered)
        self.assertIsNone(result['body_issue'])
        self.assertEqual(result['response_reference'], reference)
        self.assertEqual(result['body_digest'], 'sha256:' + hashlib.sha256(delivered.encode()).hexdigest())
        for changed in ('    ' + text, text + '\u00a0', text.replace('"4"', '“4”'),
                        text.replace('"\n', '"  \n'), text.replace('output ', 'output'),
                        text.replace('Next line.', 'Next line.\u2028'), text.replace('Next line.', 'Next line.\t')):
            with self.subTest(changed=changed):
                self.assert_draft_reference(changed, None)

    def test_draft_lookup_resolves_line_endings_only_within_the_selected_work(self):
        first = 'The report lists four checks.\nOne check used the installed copy.\nThree used the source.'
        spaced = first.replace('\n', '\r\n')
        third = first.replace('\n', '\r\n', 1)
        _, supported = self.review_explanation(first)
        self.assert_draft_reference(third, supported)
        _, rejected = self.review_explanation(spaced, verdict='unsupported')
        self.assert_draft_reference(first, supported)
        issue = self.assert_draft_issue(spaced, 'response-unsupported')
        self.assertEqual(issue['response_reference'], rejected)
        self.assert_draft_issue(third, 'response-unbound')

        self.update_criteria(self.fixture.criterion('second'))
        self.fixture.record(self.fixture.candidate(units=('second',)))
        for text in (first, spaced, third):
            with self.subTest(text=text):
                self.assert_draft_issue(text, 'review-selection-unavailable')
        _, current = self.review_explanation(third)
        self.assert_draft_reference(spaced, None)
        self.assert_draft_reference(third, current)
        self.assert_draft_reference(third + '\n', current)

    def test_an_exact_draft_of_withdrawn_work_blocks_only_another_selections_fallback(self):
        text = 'The report\u2028lists four checks.\u0085'
        self.review_explanation(text, verdict='unsupported')
        self.update_criteria(self.fixture.criterion('second'), self.fixture.criterion(
            selectable=False, summary='Report the existing Core checks and their limits.'))
        self.fixture.record(self.fixture.candidate(units=('second',)))
        _, fallback = self.review_explanation(text + '\n')
        self.assert_draft_reference(text, None)
        self.assert_draft_reference(text + '\n', fallback)
        _, exact = self.review_explanation(text)
        self.assert_draft_reference(text, exact)

    def test_agreeing_direct_and_reused_reviews_keep_their_own_sources(self):
        self.review_report()
        prior = self.observation
        self.observation = prior.with_name('direct.json')
        self.observation.write_bytes(prior.read_bytes())
        _, reference = self.review_explanation(REJECTED_STATUS_REPORT)
        self.assert_draft_reference(REJECTED_STATUS_REPORT, reference)

    def test_draft_lookup_rejects_conflicting_direct_and_reused_reviews_of_the_same_text(self):
        self.review_report(verdict='unsupported')
        self.observation.write_text('The user changed this file after the first review.')
        self.review_explanation(REJECTED_STATUS_REPORT)
        for body in (REJECTED_STATUS_REPORT, REJECTED_STATUS_REPORT.replace('\n', '\r\n', 1)):
            with self.subTest(body=body[:80]):
                conflict = self.assert_draft_issue(body, 'response-unbound')
                self.assertIsNone(conflict['response_reference'])

    def test_ambiguous_drafts_cannot_identify_withdrawal_as_the_only_issue(self):
        text = 'The report lists four checks.\nOne used the installed copy.\nThree used the source.'
        other = text.replace('\n', '\r\n')
        self.review_explanation(text)
        self.review_explanation(other, verdict='unsupported')
        self.update_criteria(self.fixture.criterion(selectable=False,
            summary='Report the existing Core checks and their limits.'))
        self.assert_draft_issue(text, 'review-criterion-withdrawn')
        for body in (other, text.replace('\n', '\r\n', 1)):
            with self.subTest(body=body):
                self.assert_draft_issue(body, 'review-selection-unavailable')

    def test_withdrawal_and_unsupported_response_do_not_identify_a_single_cause(self):
        text = 'The replay covers four earlier Stop responses.'
        self.review_explanation(text, verdict='unsupported')
        self.review_report(verdict='unsupported')
        self.update_criteria(self.fixture.criterion(selectable=False,
            summary='Report the existing Core checks and their limits.'))
        for body in (text, REJECTED_STATUS_REPORT):
            with self.subTest(body=body[:20]):
                self.assert_draft_issue(body, 'review-selection-unavailable')

    def test_unrecorded_candidate_stays_an_ordinary_answer_after_withdrawal(self):
        text = 'The source records an isolated Stop observation.'
        self.api.prepare_response_review(self.source, response_text=text,
            source_paths=[str(self.observation)], claim_statements=[text])
        self.update_criteria(self.fixture.criterion(selectable=False,
            summary='Report the existing Core checks and their limits.'))
        self.assert_draft_reference(text, None)

    def test_withdrawal_in_another_work_unit_does_not_name_a_criterion_for_the_review(self):
        self.review_report()
        self.update_criteria(self.fixture.criterion('second'))
        self.fixture.record(self.fixture.candidate(units=('first', 'second')))
        self.update_criteria(self.fixture.criterion('second', selectable=False))
        self.assert_draft_issue(REJECTED_STATUS_REPORT, 'review-selection-unavailable')

    def test_draft_lookup_accounts_for_all_selected_execution_units_in_the_reviewed_registration(self):
        first = self.fixture.criterion(summary='Report the existing Core checks and their limits.')
        second = self.fixture.criterion('second')
        self.update_criteria(second)
        self.fixture.record(self.fixture.candidate(units=('first', 'second'), selected=('first',)))
        text = 'The original observation covers this work.'
        self.review_explanation(text)
        self.update_criteria(dict(first, selectable=False), dict(second, selectable=False))
        self.assert_draft_issue(text, 'review-selection-unavailable')
        self.update_criteria(second)
        self.assert_draft_issue(text, 'review-criterion-withdrawn')

    def test_changed_review_bytes_cannot_identify_the_withdrawn_selection(self):
        body = 'Four earlier Stop responses were replayed.'
        self.review_explanation(body)
        self.update_criteria(self.fixture.criterion(selectable=False,
            summary='Report the existing Core checks and their limits.'))
        with fixtures.ledger.storage_transaction(self.fixture.root) as connection:
            connection.execute('DROP TRIGGER core_completion_responses_update')
            connection.execute("""UPDATE core_completion_responses
                SET payload_json=json_set(payload_json, '$.judgment.rationale', 'changed bytes')""")
        issue = self.assert_draft_issue(body, 'assessment-invalid')['body_issue']
        self.assertNotIn('no longer selectable', issue)

    def test_superseded_review_corruption_does_not_hide_the_review_for_the_current_selection(self):
        self.update_criteria(self.fixture.criterion('second'))
        for table, field, index in (('core_completion_responses', 'judgment.rationale', 1),
                                    ('core_completion_candidates', 'observed_at', 0)):
            with self.subTest(table=table):
                text = f'The source records the reviewed selection for {table}.'
                self.fixture.record(self.fixture.candidate(units=('first',)))
                refs = self.review_explanation(text)
                self.fixture.record(self.fixture.candidate(units=('second',)))
                _, current = self.review_explanation(text)
                with fixtures.ledger.storage_transaction(self.fixture.root) as connection:
                    connection.execute(f'DROP TRIGGER {table}_update')
                    connection.execute(f"UPDATE {table} SET payload_json=json_set(payload_json, ?, ?) WHERE reference=?",
                                       ('$.' + field, 'changed bytes', refs[index]))
                self.assert_draft_reference(text, current)
                self.fixture.record(self.fixture.candidate(units=('first',)))
                self.assert_draft_issue(text, 'assessment-invalid')


class NativeCompletionTests(unittest.TestCase):
    def test_unencodable_answer_has_no_digest_or_accepted_review(self):
        before = fixtures.ledger.read_session_state(**self.fixture.coords)
        for text in ('Answer: \ud800', '[partial-check]\n- unverified:\n  - c1: pending \ud800'):
            with self.subTest(text=ascii(text)):
                result = native_completion.assess_native_completion(self.source, text=text)
                self.assertIsNone(result['body_digest'])
                self.assertTrue(result['body_issue'].startswith('response-unbound:'))
                self.assertIn('UTF-8', result['body_issue'])
                self.assertIsNone(result['claim_judgments'])
                self.assertIsNone(result['response_reference'])
        self.assertEqual(fixtures.ledger.read_session_state(**self.fixture.coords), before)

    def setUp(self):
        self.fixture = fixtures.ResponseRouteTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.event = self.fixture.setup_owned()
        self.fixture.record()
        self.source = dict(GHOST_ALICE_CORE_ROOT=str(Path(__file__).resolve().parents[1]),
            GHOST_ALICE_SESSION_INTENT_ROOT=str(self.fixture.root),
            GHOST_ALICE_PLATFORM='codex', GHOST_ALICE_SESSION_ID='current')

    def test_rejected_progress_report_does_not_infer_a_new_completion(self):
        # Core code's Stop script did not pass this follow-up report as a completion submission after the previous repair.
        # Its words do not constitute a new structured completion submission.
        body = '''원하신 수준에는 아직 못 미칩니다. 현재 상태는 다음과 같습니다.

| 원하신 동작 | 현재 도달한 곳 |
|---|---|
| Core가 주장과 원본 근거를 검토하고, AP가 그 결과를 받아 접수·적용·정정한다 | 해당 기능은 구현됐고, 격리 검사에서 확인했습니다. |
| 기존 결과를 설명할 때 업무를 다시 실행하거나 완료 블록을 반복 제출하지 않는다 | 이번에 이 보고 경로를 수정하고 설치했습니다. |
| Core–AP 내부 처리와 사용자에게 보여 주는 업무 답변을 분리한다 | 부분적으로만 됐습니다. 기존 결과 설명은 분리했지만, 새로운 작업의 완료 보고는 여전히 출력 블록에 의존합니다. |
| 사용자 목적에 따라 필요한 후속 작업을 판단하고 실제 수행까지 이어 간다 | 판단·선택·전달 코드는 있지만, 전체 흐름이 요구대로 작동한다고 입증한 결과는 없습니다. |

가장 명확한 미완성은 방금 제 답변입니다. 긴 `[completion-check]`가 사용자 화면에 그대로 나왔습니다. 기존 보고의 반복 차단은 고쳤지만, 내부 기록 절차를 업무 답변에서 완전히 분리하지는 못했습니다.

따라서 지금은 “검증·접수·정정 기능과 특정 보고 오류를 고친 상태”입니다. 원하신 “Core와 AP가 내부에서 협력하고, 사용자는 업무 지시와 결과에 집중하는 상태”까지 완성됐다고 말할 수는 없습니다.'''
        result = native_completion.assess_native_completion(self.source, text=body)
        self.assertIsNone(result['body_issue'])
        hook = Path(__file__).parent / 'claude_stop_verification_hook.py'
        executed = subprocess.run([sys.executable, '-B', str(hook), '--platform', 'codex'],
            input=json.dumps(dict(session_id='current', last_assistant_message=body)),
            text=True, capture_output=True, check=True,
            env=dict(os.environ, **self.source, CODEX_THREAD_ID='current', PYTHONDONTWRITEBYTECODE='1'))
        assert_stop_observation(self, json.loads(executed.stdout))

    def test_prose_without_a_control_block_is_not_a_completion_submission(self):
        for text, reviewed in (('Saved report matches input', False),
                               ('Everything requested is represented here.', True)):
            with self.subTest(text=text, reviewed=reviewed):
                if reviewed:
                    self.fixture.record(self.fixture.candidate())
                result = native_completion.assess_native_completion(self.source, text=text)
                self.assertIsNone(result['body_issue'])
                self.assertEqual(result['input_event_id'], self.fixture.event)
                self.assertEqual(result['body_digest'], 'sha256:' + hashlib.sha256(text.encode()).hexdigest())

    def test_route_stays_current_after_a_new_input_and_cannot_be_replaced_by_caller_policy_fields(self):
        self.fixture.intake('New current input')
        result = native_completion.assess_native_completion(self.source)
        # The route answers the input that the response model named; a later input does not make it stale.
        self.assertEqual((result['response_route']['status'], result['completion_route']['route_binding']),
                         ('ready', 'current'))
        self.assertEqual(result['input_event_id'], self.fixture.event)
        self.assertIsNone(result['body_issue'])
        with self.assertRaises(TypeError):
            native_completion.assess_native_completion(self.source, claim_report={'valid': True})

    def test_missing_ledger_coordinates_do_not_disable_body_validation_or_create_state(self):
        result = native_completion.assess_native_completion({}, text='[completion-check]')
        self.assertIsNotNone(result['body_issue'])
        self.assertEqual(result['context_status'], 'unavailable')

    def test_route_stays_current_after_a_new_input_so_control_field_repairs_are_reported(self):
        self.fixture.intake('Is the release ready?')
        text = '[partial-check]\n- scope: partial'
        result = native_completion.assess_native_completion(self.source, text=text)
        self.assertEqual((result['response_route']['status'], result['completion_route']['route_binding']),
                         ('ready', 'current'))
        self.assertEqual(result['input_event_id'], self.fixture.event)
        # With a current route, the malformed block gets its control-field repair instead of a route registration request.
        self.assertIsNotNone(result['body_issue'])
        self.assertEqual((result['body_issue'], result['repair_target']),
                         (validate_completion_text(text), 'completion_metadata'))

    def test_missing_route_keeps_canonical_input_binding_without_inventing_selection(self):
        coords = dict(self.fixture.coords, session_id='unrouted')
        fixtures.ledger.record_turn(**coords, raw_input='Explain existing results', recording_path='hook')
        event = fixtures.ledger.read_session_state(**coords)['latest_input_event_id']
        assess = native_completion.assess_native_completion
        source = dict(self.source, GHOST_ALICE_SESSION_ID='unrouted')
        result = assess(source, text='Original accepted result')
        self.assertEqual(result['input_event_id'], event)
        self.assertIsNone(result['response_route'])
        self.assertEqual(result['completion_route']['route_binding'], 'missing')

    def test_missing_route_precedes_successive_control_field_repairs(self):
        coords = dict(self.fixture.coords, session_id='unrouted')
        fixtures.ledger.record_turn(**coords, raw_input='Is the release ready?', recording_path='hook')
        source = dict(self.source, GHOST_ALICE_SESSION_ID='unrouted')
        result = native_completion.assess_native_completion(source, text='[partial-check]\n- scope: partial')
        self.assertTrue(result['body_issue'].startswith('route-unavailable:'))
        self.assertIn('task-router', result['body_issue'])

class NativeProofBindingTests(unittest.TestCase):
    def test_cli_records_complete_partial_response_without_echoing_original(self):
        proof = self.proof.replace('[completion-check]', '[partial-check]\n- scope: partial').replace(
            '  - none', '  - AC1: Native application remains unverified')
        body = proof + '\n\nThe footer observation is retained. Native application remains unverified.'
        key = self.owner._source_stop(body, unresolved=('AC1',))['reply_key']
        shared = Path(__file__).parent
        env = dict(os.environ, **self.owner.source, PYTHONDONTWRITEBYTECODE='1')
        def cli(*args):
            return subprocess.run([sys.executable, '-B', str(shared / 'completion_assessment.py'), *args],
                env=env, encoding='utf-8', capture_output=True)
        prepared = cli('prepare-response', '--reply-key', key,
            '--verified-at', self.owner.time, '--source', str(self.owner.observation))
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
        candidate = json.loads(prepared.stdout)
        self.assertNotIn('text', candidate['response_binding'])
        self.assertNotIn('proof', candidate)
        self.assertNotIn(body, prepared.stdout)
        sources = [s['source_id'] for s in candidate['sources']]
        claims = [dict(binding_id=b['binding_id'], verdict='supported', source_ids=sources,
            rationale='The observed footer result supports only the retained partial claim.')
            for b in candidate['bindings']]
        judgment_file = self.owner.observation.with_name('review.json')
        judgment_file.write_text(json.dumps(dict(claims=claims)), encoding='utf-8')
        rejected = cli('record-response', '--candidate', candidate['candidate_reference'],
            '--judgment-file', str(judgment_file))
        self.assertNotEqual(rejected.returncode, 0)
        with self.assertRaises(self.api.CompletionAssessmentError):
            self.api.lookup_current_proof(self.owner.source, proof)
        judgment_file.write_text(json.dumps(dict(claims=claims, response=dict(
            binding_id=candidate['response_binding']['binding_id'], verdict='supported',
            source_ids=sources, rationale='The complete answer retains the same partial scope and uncertainty.'))), encoding='utf-8')
        recorded = cli('record-response', '--candidate', candidate['candidate_reference'],
            '--judgment-file', str(judgment_file))
        self.assertEqual(recorded.returncode, 0, recorded.stdout + recorded.stderr)
        receipt = json.loads(recorded.stdout)
        self.assertEqual(receipt['status'], 'reviewed')
        self.assertNotIn('response_text', receipt)
        reply = self.api.read_reply(self.owner.source, key)
        self.assertEqual(reply['text'], body)
        self.assertEqual(reply['reviews'][0]['response_reference'], receipt['response_reference'])
        self.assertIsNone(self.assess(body)['response_reference'])

    def setUp(self):
        from test_completion_assessment import CompletionAssessmentTests
        self.owner = CompletionAssessmentTests()
        self.owner.setUp()
        self.addCleanup(self.owner.doCleanups)
        self.api = completion_assessment
        self.proof = self.owner.proof()

    def assess(self, proof):
        return native_completion.assess_native_completion(
            self.owner.source, text=proof)

    def review(self, verdict='supported'):
        self.review_response(self.proof, claim_verdict=verdict)

    def test_a_well_formed_block_is_neither_an_approval_nor_a_review_request(self):
        result = self.assess(self.proof)
        self.assertIsNone(result['body_issue'])
        self.assertIsNone(result['response_reference'])
        self.assertIsNone(result['claim_judgments'])

    def test_reviewed_completion_withdrawal_preserves_the_reason_and_never_passes_the_claim(self):
        self.review_response(self.proof)
        self.assertIsNone(self.assess(self.proof)['body_issue'])
        f = self.owner.fixture
        fixtures.ledger.record_turn(**f.coords, expected_input_event_id=f.event, intent_delta={
            'acceptance_criteria': [f.criterion(summary=self.owner.summary, selectable=False)]})
        issue = self.assess(self.proof)['body_issue']
        self.assertIn('review-criterion-withdrawn:', issue)
        self.assertIn('first, revision 1', issue)
        self.assertIn('AC1', issue)
        self.assertIn('route-stale:', self.assess(self.proof + '\nAn unreviewed addition.')['body_issue'])

    def test_summary_cannot_borrow_a_proof_only_review(self):
        original = self.owner.prepare(self.proof)
        self.owner.review(original)
        for text in (self.proof,
                     self.proof + '\n\nAll security flaws are fixed and the production rollout is complete.',
                     self.proof + '\n\n설치본과 실제 호스트 적용까지 전부 완료됐습니다.'):
            with self.subTest(text=text):
                self.assertIsNone(self.assess(text)['response_reference'])

    def review_response(self, body, *, verdict='supported', claim_verdict='supported', reuse_candidate=None):
        candidate = self.api.prepare_assessment(self.owner.source, proof=self.proof,
            verified_at=self.owner.time, source_paths=[] if reuse_candidate else [str(self.owner.observation)],
            reuse_candidate=reuse_candidate, response_text=body)
        judgments = [dict(binding_id=b['binding_id'], verdict=claim_verdict,
            source_ids=[candidate['sources'][0]['source_id']], rationale='The original footer observation supports this binding.')
            for b in candidate['bindings']]
        response = dict(binding_id=candidate['response_binding']['binding_id'], verdict=verdict,
            source_ids=[candidate['sources'][0]['source_id']], rationale='The complete displayed response stays within the original footer observation.')
        self.api.record_assessment(self.owner.source, candidate['candidate_reference'], judgments,
            response_judgment=response)
        return candidate

    def test_an_expanded_response_does_not_inherit_the_original_review(self):
        body = self.proof + '\n\nThe footer correction is verified.\n'
        self.review_response(body)
        self.assertIsNone(self.assess('\n' + body + '\n')['body_issue'])
        for changed in (body + 'The deployment is complete.', 'The deployment is complete.\n' + body,
                        body.replace('footer correction', 'cloud deployment')):
            with self.subTest(changed=changed):
                self.assertIsNone(self.assess(changed)['response_reference'])

    def test_response_review_appends_to_original_proof_without_refreshing_observation(self):
        original = self.owner.prepare(self.proof)
        self.owner.review(original)
        before = self.owner.lookup(original).reference
        body = self.proof + '\n\nThe footer correction is verified.'
        self.review_response(body, reuse_candidate=original['candidate_reference'])
        self.assertIsNone(self.assess(body)['body_issue'])
        self.assertEqual(self.owner.lookup(original).reference, before)
        self.assertEqual(self.owner.lookup(original).candidate['verified_at'], self.owner.time)

    def test_unsupported_response_does_not_erase_supported_original_proof(self):
        original = self.owner.prepare(self.proof)
        self.owner.review(original)
        before = self.owner.lookup(original).reference
        for body in (self.proof, self.proof + '\n\nThe cloud deployment is complete.'):
            with self.subTest(body=body):
                self.review_response(body, verdict='unsupported', reuse_candidate=original['candidate_reference'])
                self.assertIn('response-unsupported', self.assess(body)['body_issue'] or '')
                retained = self.owner.lookup(original)
                self.assertEqual(retained.reference, before)
                self.assertEqual(retained.candidate['verified_at'], self.owner.time)

    def test_reviewed_partial_and_honest_failure_response_remain_deliverable(self):
        partial = self.proof.replace('[completion-check]', '[partial-check]\n- scope: partial').replace(
            '  - none', '  - AC1: current delivery remains unverified')
        failed = self.proof.replace('verdict: pass', 'verdict: fail')
        for proof, summary in ((partial, 'The footer observation is retained; delivery remains unverified.'),
                               (failed, 'The checked footer requirement remains unmet.')):
            with self.subTest(summary=summary):
                self.proof = proof
                body = proof + '\n\n' + summary
                self.review_response(body)
                self.assertIsNone(self.assess(body)['body_issue'])
                self.assertIsNone(self.assess(body + '\nThe entire task is complete.')['response_reference'])

    def test_stop_does_not_apply_a_draft_claim_rejection_to_a_new_reply(self):
        self.review('unsupported')
        self.assertIn('assessment-unsupported:', self.assess(self.proof)['body_issue'] or '')
        notice = self.owner._source_stop(self.proof)
        self.assertIsNone(notice['response_reference'])
        self.assertIsNone(notice['claims'])
        self.assertEqual(notice['unsupported_claims'], [])
        reply = self.api.read_reply(self.owner.source, notice['reply_key'])
        self.assertEqual(reply['review_status'], 'unreviewed')
        self.assertEqual(reply['reviews'], [])
        changed = self.proof.replace('폴더 탭의 푸터가 목록을 더 이상 가리지 않습니다.',
                                    'The writing arm is visible.')
        self.assertIsNone(self.assess(changed)['response_reference'])

    def test_available_coverage_does_not_turn_source_issues_into_semantic_refutation(self):
        independent = Path(self.owner.fixture.tmp.name) / 'independent-observation.txt'
        independent.write_text('The retained report shows the footer clear and the independent check passed.')
        criterion = dict(self.owner.fixture.criterion(revision=2, summary='Retain the independent check.'), id='AC2')
        fixtures.ledger.record_turn(**self.owner.fixture.coords,
            expected_input_event_id=self.owner.fixture.event,
            intent_delta={'acceptance_criteria': [
                self.owner.fixture.criterion(revision=2, summary=self.owner.summary), criterion]})
        route = self.owner.fixture.candidate()
        route['work_units'][0]['contract_revision'] = 2
        route['selected_criteria'][0]['contract_revision'] = 2
        route['selected_criteria'].append(dict(work_unit_id='first', contract_revision=2, criterion_id='AC2'))
        self.owner.fixture.record(route)
        self.proof = self.proof.replace('- claim-evidence-map:',
            '  - AC2: Retain the independent check. [source: user-said]\n- claim-evidence-map:')
        self.proof = self.proof.replace('- unverified:',
            '  - claim: The independent check passed.\n    criterion: AC2\n'
            '    evidence: ' + str(independent) + '\n    verdict: pass\n- unverified:')
        candidate = self.api.prepare_assessment(self.owner.source, proof=self.proof,
            verified_at=self.owner.time,
            source_paths=[str(self.owner.observation), str(independent)], response_text=self.proof)
        source_ids = {s['locator']: s['source_id'] for s in candidate['sources']}
        judgments = [dict(binding_id=b['binding_id'], verdict='supported',
            source_ids=[source_ids[str(self.owner.observation if b['criterion']['id'] == 'AC1' else independent)]],
            rationale='The identified original observation supports this criterion.') for b in candidate['bindings']]
        self.api.record_assessment(self.owner.source, candidate['candidate_reference'], judgments,
            response_judgment=dict(binding_id=candidate['response_binding']['binding_id'], verdict='supported',
                source_ids=[source_ids[str(independent)]], rationale='The retained report supports the complete answer.'))
        original = self.owner.observation.read_bytes()
        for status in ('source-changed', 'source-unavailable'):
            with self.subTest(status=status):
                if status == 'source-changed':
                    self.owner.observation.write_text('Changed bytes, with no claim review yet.')
                else:
                    self.owner.observation.unlink()
                try:
                    reviewed = self.api.lookup_current_response(self.owner.source, self.proof)
                    self.assertEqual(reviewed.source_issues, {source_ids[str(self.owner.observation)]: status})
                    self.assertEqual(self.api.assessment_coverage(reviewed, candidate['contract'], self.proof,
                        self.owner.time), {('first', 2, 'AC2')})
                    self.assertEqual(reviewed.candidate['proof'], self.proof)
                    self.assertEqual(reviewed.candidate['verified_at'], self.owner.time)
                finally:
                    self.owner.observation.write_bytes(original)
        self.assertIsNone(self.assess(self.proof)['body_issue'])

    def test_final_delivers_reviewed_honest_failure_without_changing_the_criterion(self):
        self.proof = self.proof.replace('폴더 탭의 푸터가 목록을 더 이상 가리지 않습니다.',
            'The footer still covers the list.').replace('verdict: pass', 'verdict: fail')
        self.owner.observation.write_text('The footer still covers the list.')
        before = fixtures.ledger.read_session_state(**self.owner.fixture.coords)
        try:
            self.review_response(self.proof)
        except self.api.CompletionAssessmentError as exc:
            self.fail('A supported fail verdict must reach native final delivery: ' + str(exc))
        result = self.assess(self.proof)
        self.assertIsNone(result['body_issue'])
        self.assertEqual(fixtures.ledger.read_session_state(**self.owner.fixture.coords), before)

    def test_reviewed_partial_with_only_unverified_criteria_is_deliverable(self):
        self.proof = self.proof.replace('[completion-check]', '[partial-check]\n- scope: partial')
        self.proof = self.proof.replace('  - none', '  - AC1: The bounded observation does not establish all requested behavior')
        self.review()
        result = self.assess(self.proof)
        self.assertIsNone(result['body_issue'])

    def test_reviewed_success_is_deliverable_without_changing_the_criterion(self):
        before = fixtures.ledger.read_session_state(**self.owner.fixture.coords)
        self.review()
        result = self.assess(self.proof)
        self.assertIsNone(result['body_issue'])
        reviewed = self.api.lookup_current_response(self.owner.source, self.proof)
        self.assertEqual(self.api.assessment_coverage(reviewed, reviewed.candidate['contract'], self.proof,
            self.owner.time), {('first', 1, 'AC1')})
        self.assertEqual(fixtures.ledger.read_session_state(**self.owner.fixture.coords), before)


class RuntimeInstallationIsolationTests(unittest.TestCase):
    def test_installed_stop_modules_do_not_import_later_source_edits(self):
        import shutil
        import tempfile
        import install_destination
        import install_hooks

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'source'
            source_shared = source / '_shared'
            source_shared.mkdir(parents=True)
            for path in Path(__file__).parent.iterdir():
                if path.is_file() and path.suffix in {'.py', '.mjs', '.json'}:
                    shutil.copy2(path, source_shared / path.name)
            shutil.copytree(Path(__file__).parent / 'codex_config_toml', source_shared / 'codex_config_toml',
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            ledger_relative = Path('session-intent-analyzer/scripts/session_intent_ledger.py')
            source_ledger = source / ledger_relative
            source_ledger.parent.mkdir(parents=True)
            shutil.copy2(fixtures.ROOT / ledger_relative, source_ledger)
            destination = install_destination.InstallDestination(
                mode='isolated', owned_root=str(root), platform_dir=str(root / 'platform'),
                skills_dir=str(root / 'skills'), ghost_root=str(root / 'ghost'),
                ledger_root=str(root / 'ledger'), project_root=str(root / 'project'),
                core_source_root=str(source))
            with install_destination.use(destination):
                install_hooks._prepare_destination_runtime(destination)

            # A source edit can introduce an API absent from the installed snapshot.
            with (source_shared / 'completion_check_validator.py').open('a') as stream:
                stream.write('\nuninstalled_source_api = True\n')
            (source_shared / 'completion_assessment.py').write_text(
                'from completion_check_validator import uninstalled_source_api\n')
            (source_shared / 'codex_config_toml/__init__.py').write_text(
                'raise AssertionError("Uninstalled source parser executed")\n')
            with source_ledger.open('a') as stream:
                stream.write('\ndef reconcile_native_inputs(**kwargs):\n'
                             '    raise AssertionError("Uninstalled source ledger executed")\n')

            environment = {key: value for key, value in os.environ.items()
                if not key.startswith('GHOST_ALICE_') and key not in {'CODEX_THREAD_ID', 'PYTHONPATH'}}
            environment = install_destination.binding_environment(destination, environment)
            environment.update(GHOST_ALICE_PLATFORM='claude', GHOST_ALICE_SESSION_ID='runtime-isolation')
            program = '''import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import hook_profile_gate
import native_completion
import completion_check_validator
import ledger_access
core = ledger_access.load_ledger()
core.read_response_route(root=Path(os.environ['GHOST_ALICE_SESSION_INTENT_ROOT']),
    platform='claude', session_id='runtime-isolation')
import completion_assessment, response_route, session_intent_analyzer_hook
hook_profile_gate._reconcile_native_intake(os.environ,
    {'hook_event_name': 'Stop', 'session_id': 'runtime-isolation'})
print(json.dumps({
    'ledger': core.__file__,
    'intake_ledger': session_intent_analyzer_hook.record_turn.__code__.co_filename,
    'route': response_route.__file__,
    'assessment': completion_assessment.__file__,
    'validator': completion_check_validator.__file__,
    'ledger_root': os.environ['GHOST_ALICE_SESSION_INTENT_ROOT'],
    'source_root': os.environ['GHOST_ALICE_CORE_ROOT'],
}))
'''
            result = subprocess.run([sys.executable, '-B', '-c', program, destination.runtime_shared_dir],
                env=environment, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            loaded = json.loads(result.stdout)
            runtime = Path(destination.runtime_shared_dir).resolve().parent
            self.assertEqual(Path(loaded['ledger']).resolve(), runtime / ledger_relative)
            self.assertEqual(Path(loaded['intake_ledger']).resolve(), runtime / ledger_relative)
            for key, filename in (('route', 'response_route.py'),
                                  ('assessment', 'completion_assessment.py'),
                                  ('validator', 'completion_check_validator.py')):
                self.assertEqual(Path(loaded[key]).resolve(), runtime / '_shared' / filename)
            self.assertEqual(loaded['ledger_root'], destination.ledger_root)
            self.assertEqual(loaded['source_root'], destination.core_source_root)

    def test_runtime_snapshot_drops_modules_removed_from_the_source(self):
        import shutil
        import tempfile
        import install_destination
        import install_hooks

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'source'
            source_shared = source / '_shared'
            source_shared.mkdir(parents=True)
            for name in ('native_completion.py', 'completion_route.py'):
                shutil.copy2(Path(__file__).with_name(name), source_shared / name)
            ledger_relative = Path('session-intent-analyzer/scripts/session_intent_ledger.py')
            (source / ledger_relative).parent.mkdir(parents=True)
            shutil.copy2(fixtures.ROOT / ledger_relative, source / ledger_relative)
            destination = install_destination.InstallDestination(
                mode='isolated', owned_root=str(root), platform_dir=str(root / 'platform'),
                skills_dir=str(root / 'skills'), ghost_root=str(root / 'ghost'),
                ledger_root=str(root / 'ledger'), project_root=str(root / 'project'),
                core_source_root=str(source))
            with install_destination.use(destination):
                install_hooks._prepare_destination_runtime(destination)
                runtime = Path(destination.runtime_shared_dir)
                retired = runtime / 'retired_module.py'
                retired.write_text('raise AssertionError("a module removed from the source was imported")\n')
                (runtime / '__pycache__').mkdir()
                (runtime / 'notes.txt').write_text('not a runtime module\n')
                install_hooks._prepare_destination_runtime(destination)
            self.assertFalse(retired.exists())
            self.assertTrue((runtime / 'native_completion.py').is_file())
            self.assertTrue((runtime / '__pycache__').is_dir())
            self.assertTrue((runtime / 'notes.txt').is_file())


if __name__ == '__main__':
    unittest.main()

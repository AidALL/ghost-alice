"""The response model makes per-claim and whole-response judgments; Core records and binds its exact reviewed material."""
import copy
from contextlib import closing
import completion_assessment
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest import mock

import test_response_route as fixtures
from stop_hook_testing import assert_stop_observation


class ReviewReceiptTests(unittest.TestCase):
    def test_long_claims_and_criterion_prose_do_not_echo_and_original_is_unchanged(self):
        import completion_assessment as api
        claim = 'authored long answer ' * 10000
        result = dict(candidate_reference='candidate', bindings=[dict(binding_id='binding',
            claim_index=0, claim=claim, criterion=dict(id='AC1', work_unit_id='work',
            contract_revision=1, summary='criterion body ' * 1000))])
        original = copy.deepcopy(result)
        receipt = api.review_receipt(result)
        self.assertFalse(claim in json.dumps(receipt), 'Receipt must not repeat the authored claim')
        self.assertFalse('criterion body' in json.dumps(receipt), 'Receipt must identify the criterion without its prose')
        self.assertEqual(receipt['bindings'][0], dict(binding_id='binding', claim_index=0,
            criterion=dict(id='AC1',work_unit_id='work',contract_revision=1)))
        self.assertTrue(result == original, 'Preparing the receipt must preserve the original review input')


class CompletionAssessmentTests(unittest.TestCase):
    def register_undeclared_route(self, **selection):
        candidate = self.fixture.candidate(**selection)
        candidate['declared_remaining_work'] = {'decision': 'undecided'}
        return self.fixture.record(candidate)['registration_sequence']

    def test_undecided_follow_up_prevents_new_drafts_but_not_review_of_the_delivered_answer(self):
        import stop_notice
        api = completion_assessment
        ledger = fixtures.ledger
        text = self.proof()
        candidate = api.prepare_response_review(self.source, response_text=text,
            source_paths=[str(self.observation)], verified_at=self.time)
        api.record_response_review(self.source, candidate['candidate_reference'], self.response_review(candidate))
        sequence = self.register_undeclared_route()
        history = ledger.read_response_route_at(**self.fixture.coords, registration_sequence=sequence)
        self.assertEqual(history['digest_verification'], 'verified')
        self.assertNotIn('declared_remaining_work', history)
        before = ledger.read_session_state(**self.fixture.coords)
        self._source_stop(text)
        notice = stop_notice.build_stop_notice('codex', dict(session_id='current', last_assistant_message=text), self.source)
        self.assertEqual(notice['remaining_work'], {'declared': False})
        explanation = 'The footer is clear of the list.'
        for body, options in ((text, dict(verified_at=self.time)), (explanation, dict(claim_statements=[explanation]))):
            with self.subTest(body=body), self.assertRaisesRegex(api.CompletionAssessmentError, 'declared_remaining_work'):
                api.prepare_response_review(self.source, response_text=body,
                    source_paths=[str(self.observation)], **options)
        actual = self.assessment_cli('prepare-response', '--reply-key', notice['reply_key'], '--source', self.observation,
            '--verified-at', self.time)
        api.record_response_review(self.source, actual['candidate_reference'], self.response_review(actual))
        self.assertEqual(api.read_reply(self.source, notice['reply_key'])['review_status'], 'reviewed')
        self.assertEqual(ledger.read_session_state(**self.fixture.coords), before)
        self.fixture.record()
        self._source_stop(text)
        api.prepare_response_review(self.source, response_text=explanation,
            source_paths=[str(self.observation)], claim_statements=[explanation])
        self.assertEqual(ledger.read_response_route_at(**self.fixture.coords, registration_sequence=sequence), history)

    def check_pending_review(self, candidate):
        api = completion_assessment

        def record():
            if 'response_binding' not in candidate:
                return self.review(candidate)
            return api.record_response_review(self.source, candidate['candidate_reference'], self.response_review(candidate))

        def references():
            with fixtures.ledger._read_connection(self.fixture.root) as db:
                return [db.execute('SELECT reference FROM ' + table + ' ORDER BY reference').fetchall()
                        for table in ('core_completion_candidates', 'core_completion_assessments', 'core_completion_responses')]

        self.register_undeclared_route()
        before = references()
        self.fixture.intake('A later input does not replace the currently answered one.')
        with self.assertRaises(api.CompletionAssessmentError) as error:
            record()
        self.assertEqual(error.exception.reason, 'remaining-work-required')
        self.assertEqual(references(), before)
        self.fixture.record()
        receipt = record()
        self.register_undeclared_route()
        recorded = references()
        self.assertNotEqual(recorded, before)
        self.assertEqual(record(), receipt)
        self.assertEqual(references(), recorded)

    def test_first_explanation_review_requires_a_declaration_but_replay_does_not(self):
        text = self.observation.read_text()
        self.check_pending_review(completion_assessment.prepare_response_review(self.source, response_text=text,
            source_paths=[str(self.observation)], claim_statements=[text]))

    def test_first_completion_review_requires_a_declaration_but_replay_does_not(self):
        self.check_pending_review(self.prepare(response_text=self.proof()))

    def test_first_proof_review_requires_a_declaration_but_replay_does_not(self):
        self.check_pending_review(self.prepare())

    def test_first_response_reusing_a_judged_proof_requires_its_own_declaration(self):
        original = self.prepare()
        self.review(original)
        self.check_pending_review(completion_assessment.prepare_response_review(self.source,
            response_text=self.observation.read_text(), source_paths=[], reuse_candidate=original['candidate_reference']))

    def test_an_undeclared_route_for_another_input_does_not_control_historical_recording(self):
        api = completion_assessment
        text = self.observation.read_text()
        candidate = api.prepare_response_review(self.source, response_text=text,
            source_paths=[str(self.observation)], claim_statements=[text])
        original_event = self.fixture.event
        self.fixture.event = self.fixture.intake('A different request.')
        self.register_undeclared_route()
        current = fixtures.ledger.read_session_state(**self.fixture.coords)
        api.record_response_review(self.source, candidate['candidate_reference'], self.response_review(candidate))
        self.assertEqual(fixtures.ledger.read_session_state(**self.fixture.coords), current)
        with self.assertRaises(api.ResponseReviewNotRecorded):
            api.lookup_current_response(self.source, text)
        self.fixture.record(event=original_event)
        self.assertEqual(api.lookup_current_response(self.source, text)['candidate_reference'], candidate['candidate_reference'])

    def test_recording_for_a_previous_selection_cannot_supply_the_current_answer(self):
        api = completion_assessment
        body = self.observation.read_text()
        candidate = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], claim_statements=[body])
        self.register_undeclared_route(units=())
        api.record_response_review(self.source, candidate['candidate_reference'], self.response_review(candidate))
        with self.assertRaises(api.CompletionAssessmentError) as rejected:
            api.lookup_current_response(self.source, body)
        self.assertEqual(rejected.exception.reason, 'review-selection-unavailable')
        self.fixture.record()
        self.assertEqual(api.lookup_current_response(self.source, body)['candidate_reference'], candidate['candidate_reference'])

    def test_changing_only_the_declaration_preserves_review_and_source_checks(self):
        import stop_notice
        api = completion_assessment
        text = 'The captured result shows the footer clear of the list.'
        candidate = api.prepare_response_review(self.source, response_text=text,
            source_paths=[str(self.observation)], claim_statements=[text])
        review = self.response_review(candidate)
        route = self.fixture.candidate()
        with self.assertRaises(api.CompletionAssessmentError):
            api.record_response_review(self.source, candidate['candidate_reference'],
                dict(review, declared_remaining_work=route['declared_remaining_work']))
        receipt = api.record_response_review(self.source, candidate['candidate_reference'], review)
        route['declared_remaining_work']['items'] = [dict(criterion_refs=route['selected_criteria'],
            reason='The tablet layout still needs a check.', next_information='Obtain the tablet capture.',
            prerequisite='missing', source_refs=[])]
        for selection, expected in ((route, 'notice'), (self.fixture.candidate(), 'quiet')):
            self.fixture.record(selection)
            notice = stop_notice.build_stop_notice('codex', dict(session_id='current', last_assistant_message=text), self.source)
            self.assertEqual((notice['state'], notice['issues']), (expected, []))
            self.assertEqual([row['reason'] for row in notice['remaining_work']['items']],
                             [row['reason'] for row in selection['declared_remaining_work']['items']])
            self.assertEqual(api.lookup_current_response(self.source, text)['candidate_reference'], candidate['candidate_reference'])
            with fixtures.ledger._read_connection(self.fixture.root) as db:
                records = db.execute('SELECT reference FROM core_completion_responses').fetchall()
            self.assertEqual(records, [(receipt['response_reference'],)])
        self._source_stop(text)
        self.observation.write_text('A different capture.')
        self._source_stop(text)
        with self.assertRaises(api.CompletionAssessmentError) as caught:
            api.lookup_current_response(self.source, text)
        self.assertEqual(caught.exception.reason, 'source-changed')

    def test_legacy_explanation_route_reuse_authenticates_original_before_alias_comparison(self):
        api = completion_assessment
        text = 'The captured result shows the footer clear of the list.'
        current = api.prepare_response_review(self.source, response_text=text,
            source_paths=[str(self.observation)], claim_statements=[text])
        legacy = self.stored_candidate(current)
        legacy['route']['schema_version'] = 'response-route.v1'
        for row in legacy['route']['work_units'] + legacy['route']['selected_criteria']:
            row['admitted'] = row.pop('selectable')
        reference = api.json_digest(legacy)
        core, root, _ = api._coordinates(self.source)
        with core._transaction(root) as connection:
            connection.execute('INSERT INTO core_completion_candidates VALUES (?,?,?)',
                (reference, reference, api.canonical_json(legacy)))
        review = self.response_review(current)
        recorded = api.record_response_review(self.source, reference, review)
        self.assertEqual(api.lookup_current_response(self.source, text)['candidate_reference'], reference)
        reused = api.prepare_response_review(self.source, response_text=text,
            source_paths=[str(self.observation)], claim_statements=[text])
        self.assertEqual(reused['candidate_reference'], reference)
        self.assertEqual(self.stored_candidate(reused), legacy)
        # A value with canonical bytes' digest cannot authenticate legacy bytes.
        bad = copy.deepcopy(legacy); bad['observed_at'] = 'legacy-corrupt'
        wrong_ref = api.json_digest(dict(bad, route=api.route_comparison_view(bad['route'])))
        with core._transaction(root) as connection:
            connection.execute('INSERT INTO core_completion_candidates VALUES (?,?,?)',
                (wrong_ref, wrong_ref, api.canonical_json(bad)))
        with self.assertRaisesRegex(api.CompletionAssessmentError, 'bytes do not match'):
            api.record_response_review(self.source, wrong_ref, review)
        self.assertEqual(recorded['status'], 'reviewed')
        self.fixture.event = self.fixture.intake('A different input for the same work.')
        self.fixture.record()
        with self.assertRaises(api.CompletionAssessmentError):
            api.lookup_current_response(self.source, text)

    def test_legacy_proof_contract_reuses_original_binding_and_rejects_changed_condition(self):
        api = completion_assessment
        self.fixture.root = self.fixture.root.with_name('legacy-proof-ledger')
        self.fixture.coords['root'] = self.fixture.root
        self.source['GHOST_ALICE_SESSION_INTENT_ROOT'] = str(self.fixture.root)
        fixtures.create_v1_database(self.fixture.root)
        self.register_criterion()
        state = fixtures.ledger.read_session_state(**self.fixture.coords)
        state['schema_version'] = 'session-intent-ledger.v1'
        for criterion in state['acceptance_criteria']:
            criterion['admitted'] = criterion.pop('selectable')
        with fixtures.ledger.storage_transaction(self.fixture.root) as connection:
            connection.execute('UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?',
                (json.dumps(state), self.fixture.coords['platform'], self.fixture.coords['session_id']))
        original = self.prepare()
        legacy = json.loads(json.dumps({k: v for k, v in original.items() if k != 'candidate_reference'}))
        for row in legacy['contract']['criteria']:
            row['admitted'] = row.pop('selectable')
        for binding in legacy['bindings']:
            binding['criterion']['admitted'] = binding['criterion'].pop('selectable')
            binding['binding_id'] = api.json_digest({k:v for k,v in binding.items() if k != 'binding_id'})
        reference = api.json_digest(legacy)
        core, root, _ = api._coordinates(self.source)
        with core._transaction(root) as connection:
            connection.execute('INSERT INTO core_completion_candidates VALUES (?,?,?)',
                (reference, api._lookup_key(legacy['contract'], legacy['proof'], legacy['verified_at']), api.canonical_json(legacy)))
        legacy['candidate_reference'] = reference
        recorded = self.review(legacy)
        found = api.lookup_current_proof(self.source, self.proof())
        self.assertEqual(found.reference, recorded['assessment_reference'])
        reply = 'The earlier observation remains recorded.'
        prepared = api.prepare_response_review(self.source, response_text=reply, source_paths=[], reuse_candidate=reference)
        # A response written before the rename retains its old contract bytes as well as its old proof.
        legacy_response = self.stored_candidate(prepared)
        for criterion in legacy_response['contract']['criteria']:
            criterion['admitted'] = criterion.pop('selectable')
        response_reference = api.json_digest(legacy_response)
        with core._transaction(root) as connection:
            connection.execute('INSERT INTO core_completion_candidates VALUES (?,?,?)',
                (response_reference, api._lookup_key(legacy_response['contract'], legacy_response['proof'],
                    legacy_response['verified_at']), api.canonical_json(legacy_response)))
        api.record_response_review(self.source, response_reference, self.response_review(prepared))
        self.assertEqual(api.lookup_current_response(self.source, reply).reference, found.reference)
        self.assertEqual(self.stored_candidate({'candidate_reference': response_reference}), legacy_response)
        self.assertEqual(fixtures.ledger.read_session_state(**self.fixture.coords), state)
        for change in ('condition', 'owner', 'revision'):
            current_contract = copy.deepcopy(found.candidate['contract'])
            if change == 'condition':
                current_contract['criteria'][0]['summary'] = 'Different required result'
            elif change == 'owner':
                current_contract['owner']['session_id'] = 'other'
            else:
                current_contract['contract_revision'] += 1
            with self.subTest(change=change), self.assertRaises(api.CompletionAssessmentError):
                api.lookup_assessment(self.source, current_contract, self.proof(), self.time)

    def test_source_use_judgment_shares_the_response_review_transaction(self):
        from unittest.mock import patch
        api = completion_assessment
        candidate = api.prepare_response_review(self.source, response_text=self.proof(),
            source_paths=[str(self.observation)], verified_at=self.time)
        review = self.response_review(candidate)
        received = []
        def record(source, event, judgments, *, transaction):
            self.assertIsNotNone(transaction)
            received.append((event, judgments))
            transaction.execute('CREATE TABLE integrated_use_marker(value TEXT)')
            transaction.execute("INSERT INTO integrated_use_marker VALUES ('bound')")
            return dict(status='recorded', references=['use-judgment'])
        judgments = [dict(use_reference='use', disposition='replace', summary='Conclusion', next_need='Changed purpose')]
        with patch('response_context_use.record_use_judgments', record, create=True):
            result = api.record_response_review(self.source, candidate['candidate_reference'], review,
                context_use_judgments=judgments, expected_input_event_id=self.fixture.event)
        self.assertEqual(received, [(self.fixture.event, judgments)])
        self.assertEqual(result['context_use_judgments']['status'], 'recorded')
        with closing(sqlite3.connect(self.fixture.root / 'ghost-state.sqlite3')) as connection:
            self.assertEqual(connection.execute('SELECT value FROM integrated_use_marker').fetchall(), [('bound',)])

    def test_completion_review_and_post_use_judgments_must_name_the_same_input(self):
        api = completion_assessment
        candidate = api.prepare_response_review(self.source, response_text=self.proof(),
            source_paths=[str(self.observation)], verified_at=self.time)
        second = self.fixture.intake('another request')
        from unittest.mock import patch
        with patch('response_context_use.record_use_judgments', return_value={}) as record, \
                self.assertRaisesRegex(api.CompletionAssessmentError, 'same input'):
            api.record_response_review(self.source, candidate['candidate_reference'], self.response_review(candidate),
                context_use_judgments=[], expected_input_event_id=second)
        record.assert_not_called()

    def test_rejected_source_use_judgment_rolls_back_the_response_review(self):
        from unittest.mock import patch
        api = completion_assessment
        candidate = api.prepare_response_review(self.source, response_text=self.proof(),
            source_paths=[str(self.observation)], verified_at=self.time)
        review = self.response_review(candidate)
        core, root, _ = api._coordinates(self.source)
        with core._read_connection(root) as connection:
            before = connection.execute('SELECT count(*) FROM core_completion_responses').fetchone()[0]
        with patch('response_context_use.record_use_judgments', side_effect=ValueError('source not read'), create=True):
            with self.assertRaisesRegex(ValueError, 'source not read'):
                api.record_response_review(self.source, candidate['candidate_reference'], review,
                    context_use_judgments=[], expected_input_event_id=self.fixture.event)
        with core._read_connection(root) as connection:
            self.assertEqual(connection.execute('SELECT count(*) FROM core_completion_responses').fetchone()[0], before)

    def test_selected_original_claim_lookup_preserves_owner_binding(self):
        candidate = self.prepare()
        api = completion_assessment
        selected = api.read_review_claims(self.source, candidate['candidate_reference'], [0])
        self.assertEqual(selected, [candidate['bindings'][0]])
        with self.assertRaises(api.CompletionAssessmentError):
            api.read_review_claims(dict(self.source, GHOST_ALICE_SESSION_ID='foreign'),
                                   candidate['candidate_reference'], [0])

    def assessment_cli(self, *args, expected_exit=0):
        # Reject locale-default file I/O even on UTF-8 hosts, and start stdout in CP949.
        script = Path(__file__).with_name('completion_assessment.py')
        run = subprocess.run([sys.executable, '-B', '-X', 'warn_default_encoding',
            '-W', 'error::EncodingWarning', str(script), *args], capture_output=True,
            env=dict(os.environ, **self.source, PYTHONUTF8='0', PYTHONIOENCODING='cp949'))
        self.assertEqual(run.returncode, expected_exit, (run.stdout, run.stderr))
        return json.loads(run.stdout.decode('utf-8'))

    def test_cli_reviews_original_prose_by_character_range_and_never_retypes_the_claim(self):
        claim = '폴더 탭의 푸터가 목록을 가리지 않습니다.'
        body = '관찰 결과 🗂\r\n' + claim + '\r\n'
        key = self._source_stop(body)['reply_key']
        start = body.index(claim)
        end = start + len(claim)
        candidate = self.assessment_cli('prepare-response', '--reply-key', key,
            '--claim-span', f'{start}:{end}', '--source', self.observation)
        self.assertNotIn('text', candidate['response_binding'])
        self.assertNotIn('claim', candidate['bindings'][0])
        review = self.response_review(candidate)
        review['response']['rationale'] = '전체 답변이 원본과 일치합니다.'
        judgment = self.observation.with_name('review.json')
        judgment.write_text(json.dumps(review, ensure_ascii=False), encoding='utf-8')
        recorded = self.assessment_cli('record-response', '--candidate', candidate['candidate_reference'],
            '--judgment-file', judgment)
        self.assertEqual(recorded['status'], 'reviewed')
        reply = self.assessment_cli('read-reply', '--reply-key', key)
        self.assertEqual(reply['text'], body)
        original, = reply['reviews']
        self.assertEqual(original['response'], review['response'])
        span, = original['bindings']
        self.assertEqual(reply['text'][span['start']:span['end']], claim)

    def test_multiline_claim_must_identify_one_original_wording(self):
        api = completion_assessment
        first, second = 'a\r\nb\nc', 'a\nb\r\nc'
        both = first + '\n' + second
        chosen = api.prepare_response_review(self.source, response_text=both,
            source_paths=[str(self.observation)], claim_statements=[second])
        self.assertEqual(self.stored_candidate(chosen)['bindings'][0]['claim'], second)
        for body, selected in (('a\r\nb', ['a\nb', 'a\r\nb']),
                               (both, ['a\nb\nc']), (both, [first, second]),
                               ('a\r\nb', ['a\rb']), ('a\r\nb', ['a\r']),
                               ('a\u2028b', ['a\nb']), ('a\u0085b', ['a\nb']),
                               ('a  \r\nb', ['a\nb'])):
            with self.subTest(body=body, selected=selected):
                with self.assertRaises(api.CompletionAssessmentError) as error:
                    api.prepare_response_review(self.source, response_text=body,
                        source_paths=[str(self.observation)], claim_statements=selected)
                self.assertEqual(error.exception.reason, 'response-unbound')

    def test_cli_read_claims_emits_utf8_on_cp949_stdout(self):
        claim = '📖 푸터가 목록을 가리지 않습니다.'
        candidate = completion_assessment.prepare_response_review(self.source, response_text=claim,
            source_paths=[str(self.observation)], claim_statements=[claim])
        selected = self.assessment_cli('read-claims', '--candidate', candidate['candidate_reference'], '--index', '0')
        self.assertEqual(selected, [dict(candidate['bindings'][0], claim=claim)])

    def test_retained_inline_original_is_referenced_without_copying_its_body(self):
        import base64
        from source_reference import source_text, CORE_FORMAT
        api = completion_assessment
        raw = self.observation.read_bytes()
        original = dict(locator=str(self.observation), digest=api.text_digest(raw),
            bytes_base64=base64.b64encode(raw).decode(), text=raw.decode())
        original['source_id'] = api.json_digest(original)
        core, root, owner = api._coordinates(self.source)
        record = dict(intent_root=str(root), owner=owner, sources=[original])
        reference = api.json_digest(record)
        with core._transaction(root) as connection:
            api._schema(connection)
            connection.execute('INSERT INTO core_completion_candidates VALUES (?,?,?)',
                (reference, reference, api.canonical_json(record)))
        refs = api._record_source_references(record['sources'], root, owner, reference)
        self.assertEqual(refs[0]['storage'], CORE_FORMAT)
        self.assertNotIn('text', refs[0])
        self.assertNotIn('bytes_base64', refs[0])
        self.observation.unlink()
        native_connect = sqlite3.connect
        opened = []
        def track_connection(*args, **kwargs):
            connection = native_connect(*args, **kwargs)
            opened.append(connection)
            self.addCleanup(connection.close)
            return connection
        with mock.patch('source_reference.sqlite3.connect', side_effect=track_connection):
            self.assertEqual(source_text(refs[0]), raw.decode())
            foreign = dict(refs[0], owner=dict(platform='codex', session_id='other'))
            with self.assertRaises(ValueError):
                source_text(foreign)
            with self.assertRaises(ValueError):
                source_text(dict(refs[0], digest='sha256:altered'))
        self.assertEqual(len(opened), 3)
        for connection in opened:
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute('SELECT 1')

        # Physical relocation does not change the authenticated original root,
        # owner, candidate hash or source locator.
        relocated = root.parent / 'relocated-ledger'
        relocated.mkdir()
        with (core._read_connection(root) as old,
              closing(sqlite3.connect(relocated / 'ghost-state.sqlite3')) as new):
            old.backup(new)
        root.rename(root.with_name(root.name + '-retired'))
        self.assertEqual(source_text(refs[0], storage_root=relocated), raw.decode())
        from source_reference import verify_source
        verify_source(refs[0], storage_root=relocated)
        for changed in (dict(refs[0], intent_root=str(relocated)), foreign,
                        dict(refs[0], digest='sha256:altered'),
                        dict(refs[0], locator='different-original'),
                        dict(refs[0], candidate_reference='sha256:altered')):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                source_text(changed, storage_root=relocated)
        with self.assertRaises(OSError):
            source_text(refs[0])
        with self.assertRaises(OSError):
            source_text(refs[0], storage_root=relocated.parent / 'wrong-ledger')
        self.assertFalse((relocated.parent / 'wrong-ledger').exists())

    def test_assessment_stores_candidate_reference_without_duplicate_candidate(self):
        api = completion_assessment
        candidate = self.prepare()
        receipt = self.review(candidate)
        core, root, _ = api._coordinates(self.source)
        with core._read_connection(root) as connection:
            stored = api._stored(connection, 'core_completion_assessments', receipt['assessment_reference'])
        self.assertNotIn('candidate', stored)
        self.assertEqual(self.lookup(candidate).candidate['sources'], candidate['sources'])

    def test_new_review_stores_source_reference_without_original_body(self):
        api = completion_assessment
        original = 'original source body not copied into review records ' * 1000
        self.observation.write_text(original)
        body = 'The captured result shows the footer clear of the list.'
        candidate = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], claim_statements=[body])
        stored = self.stored_candidate(candidate)
        self.assertNotIn('text', stored['sources'][0])
        self.assertNotIn('bytes_base64', stored['sources'][0])
        self.assertLess(len(json.dumps(stored)), 16000)
        self.assertNotIn(original, json.dumps(stored))

    def _compare_legacy_draft(self, text, *, issues=()):
        """Explicitly query historical drafts. This is not a delivery."""
        from native_completion import assess_native_completion
        result = assess_native_completion(self.source, text=text)
        issue = result['body_issue']
        self.assertEqual([issue.split(':', 1)[0]] if issue else [], list(issues))
        return result

    def _source_stop(self, text, *, issues=(), unresolved=()):
        """Run a new Stop process against this test's actual review records."""
        home = self.fixture.tmp.name
        env = {k: v for k, v in os.environ.items() if k.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC'}}
        env.update(self.source, HOME=home, USERPROFILE=home, TMPDIR=home, TEMP=home, TMP=home, PYTHONUTF8='1')
        hook = Path(__file__).with_name('claude_stop_verification_hook.py')
        stopped = subprocess.run([sys.executable, '-B', str(hook), '--platform', 'codex'],
            input=json.dumps(dict(session_id='current', last_assistant_message=text)),
            capture_output=True, encoding='utf-8', check=True, env=env, cwd=home)
        output = json.loads(stopped.stdout)
        notice = output['stop_notice']
        self.assertIs(output['continue'], True)
        self.assertEqual(notice['body_digest'], completion_assessment.text_digest(text))
        self.assertEqual(notice['input_event_id'], self.fixture.event)
        self.assertEqual([item['code'] for item in notice['issues']], list(issues))
        self.assertEqual([item['criterion'] for item in notice['unresolved_criteria']], list(unresolved))
        self.assertEqual(notice['state'], 'notice' if issues or unresolved else 'quiet')
        self.assertEqual('systemMessage' in output, bool(issues or unresolved))
        return notice

    def test_opposing_reviews_stay_with_one_observation_even_when_text_and_input_repeat(self):
        api = completion_assessment
        text = 'The footer is clear. The list is visible.'
        first, second = [self._source_stop(text)['reply_key'] for _ in range(2)]
        self.assertNotEqual(first, second)
        a, b = [api.prepare_reply_review(self.source, key, source_paths=[str(self.observation)],
                                          claim_spans=[(0, 20), (21, len(text))]) for key in (first, second)]
        review = self.response_review(a)
        with self.assertRaises(api.CompletionAssessmentError):
            api.record_response_review(self.source, b['candidate_reference'], review)
        api.record_response_review(self.source, a['candidate_reference'], review)
        # A second reviewer addresses only the last claim, making it first in that review.
        subset = api.prepare_reply_review(self.source, first, source_paths=[str(self.observation)],
                                          claim_spans=[(21, len(text))])
        objection = self.response_review(subset)
        objection['claims'][0]['verdict'] = 'unsupported'
        api.record_response_review(self.source, subset['candidate_reference'], objection)
        self.observation.unlink()
        old = api.read_reply(self.source, first, include_text=False)
        self.assertEqual(old['review_status'], 'conflict')
        self.assertCountEqual([r['claims'][-1]['verdict'] for r in old['reviews']], ['supported', 'unsupported'])
        self.assertEqual(api.read_reply(self.source, second)['review_status'], 'unreviewed')

    def test_review_the_delivered_block_once_under_its_original_selection(self):
        api = completion_assessment
        body = self.proof() + '\n\n실제 답변 원문입니다.  \r\n'
        event = self.fixture.event
        fixtures.ledger.record_turn(**self.fixture.coords, expected_input_event_id=event,
            intent_delta={'current_goal': 'Report the layout check.', 'constraints': ['Do not install.']})
        self.fixture.record()
        notice = self._source_stop(body)
        key = notice['reply_key']
        self.assertIsNone(notice['response_reference'])
        self.register_criterion()
        fixtures.ledger.record_turn(**self.fixture.coords, expected_input_event_id=self.fixture.event,
            intent_delta={'current_goal': 'Install the update.', 'constraints': []})
        self.fixture.record()
        other = self._source_stop(body)
        self.assertNotEqual(other['reply_key'], key)
        self.assertEqual(self.assessment_cli('list-replies', '--input-event-id', event), [key])
        reply = self.assessment_cli('read-reply', '--reply-key', key)
        self.assertEqual(reply['text'], body)
        self.assertEqual(reply['intent_at_delivery']['current_goal'], 'Report the layout check.')
        self.assertEqual(reply['intent_at_delivery']['constraints'], ['Do not install.'])
        self.assertEqual(reply['route']['registration_sequence'], notice['registration_sequence'])
        self.assertEqual(reply['route']['input_event_id'], event)
        self.assertEqual(reply['reviews'], [])
        candidate = self.assessment_cli('prepare-response', '--reply-key', key, '--source', self.observation,
            '--verified-at', self.time)
        self.assertNotIn('text', candidate['response_binding'])
        self.assertEqual(candidate['bindings'][0]['criterion']['id'], 'AC1')
        review = self.response_review(candidate)
        ref = candidate['candidate_reference']
        recorded = api.record_response_review(self.source, ref, review)
        self.assertEqual(recorded, api.record_response_review(self.source, ref, review))
        self.assertEqual(recorded['status'], 'reviewed')
        self.observation.unlink()
        result = self.assessment_cli('read-reply', '--reply-key', key, '--without-text')
        self.assertNotIn('text', result)
        self.assertEqual(result['reviews'][0]['response'], review['response'])
        self.assertEqual(api.read_reply(self.source, other['reply_key'])['reviews'], [])
        with self.assertRaises(ValueError):
            api.read_reply(dict(self.source, GHOST_ALICE_SESSION_ID='other', CODEX_THREAD_ID='other'), key)
        core, root, _ = api._coordinates(self.source)
        with core._read_connection(root) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM core_reply_texts').fetchone()[0], 2)
            for table in ('core_completion_candidates', 'core_completion_responses'):
                payload, = db.execute('SELECT payload_json FROM ' + table).fetchone()
                self.assertNotIn('실제 답변 원문', json.dumps(json.loads(payload), ensure_ascii=False))
                self.assertNotIn('[completion-check]', payload)

    def test_reuse_preserves_original_time_and_names_the_new_input(self):
        api = completion_assessment
        first = self.prepare(response_text=self.proof())
        api.record_response_review(self.source, first['candidate_reference'], self.response_review(first),
            expected_input_event_id=self.fixture.event)
        self._source_stop(self.proof())
        self.fixture.event = self.fixture.intake('What did the previous layout check show?')
        self.fixture.record()
        text = 'The previous check found the footer clear of the list.'
        reuse = api.prepare_response_review(self.source, response_text=text,
            source_paths=[], reuse_candidate=first['candidate_reference'])
        old, new = self.stored_candidate(first), self.stored_candidate(reuse)
        self.assertNotEqual(old['input_event_id'], new['input_event_id'])
        self.assertEqual(new['input_event_id'], self.fixture.event)
        self.assertEqual(new['reuse_candidate'], first['candidate_reference'])
        self.assertEqual(new['verified_at'], old['verified_at'])
        review = self.response_review(reuse)
        captured = self.observation.read_bytes()
        self.observation.write_text('Different result before the new answer was reviewed.')
        with self.assertRaises(api.CompletionAssessmentError) as changed:
            api.record_response_review(self.source, reuse['candidate_reference'], review)
        self.assertEqual(changed.exception.reason, 'source-changed')
        self.observation.write_bytes(captured)
        api.record_response_review(self.source, reuse['candidate_reference'], review,
            expected_input_event_id=self.fixture.event)

    def test_reuse_checks_the_cited_claim_and_answer_sources_only(self):
        api = completion_assessment
        unused = self.observation.with_name('unused.txt')
        unused.write_bytes(b'Unrelated observation')
        whole = self.observation.with_name('whole.txt')
        whole.write_bytes(b'The footer is below the last list item with no overlap.')
        text = self.proof()
        candidate = api.prepare_response_review(self.source, response_text=text, verified_at=self.time,
            source_paths=[str(self.observation), str(unused), str(whole)])
        sources = self.stored_candidate(candidate)['sources']
        ids = {Path(row['locator']): row['source_id'] for row in sources}
        self.assertEqual(set(ids), {self.observation, unused, whole})
        self.assertEqual(len(set(ids.values())), 3)
        review = self.response_review(candidate)
        for claim in review['claims']:
            claim['source_ids'] = [ids[self.observation]]
        review['response']['source_ids'] = [ids[whole]]
        api.record_response_review(self.source, candidate['candidate_reference'], review,
            expected_input_event_id=self.fixture.event)
        unused.unlink()
        api.lookup_current_response(self.source, text)
        whole.unlink()
        with self.assertRaises(api.CompletionAssessmentError) as caught:
            api.lookup_current_response(self.source, text)
        self.assertEqual(caught.exception.source_issues, {ids[whole]: 'source-unavailable'})

    def test_partial_stop_keeps_an_unresolved_criterion_when_a_source_disappears(self):
        text = self.proof().replace('[completion-check]', '[partial-check]\n- scope: partial')
        text = text.replace('  - none', '  - AC1: unresolved')
        candidate = self.prepare(text, response_text=text)
        completion_assessment.record_response_review(self.source, candidate['candidate_reference'],
            self.response_review(candidate), expected_input_event_id=self.fixture.event)
        self.observation.unlink()
        self._source_stop(text, unresolved=('AC1',))

    def test_reusing_proof_does_not_reuse_a_whole_answer_verdict_on_another_input(self):
        api = completion_assessment
        body = self.proof()
        first_event = self.fixture.event
        first = self.prepare(response_text=body)
        original = api.record_response_review(self.source, first['candidate_reference'], self.response_review(first))
        for prompt, verdict in [('Explain the method without repeating the report.', 'unsupported'),
                                ('Repeat the report.', 'supported')]:
            self.fixture.event = self.fixture.intake(prompt)
            self.fixture.record()
            with self.subTest(prompt=prompt, stage='before'):
                self.assertIsNone(self._source_stop(body)['response_reference'])
            with self.subTest(prompt=prompt, stage='reviewed'):
                reuse = api.prepare_response_review(self.source, response_text=body, source_paths=[],
                                                    reuse_candidate=first['candidate_reference'])
                review = self.response_review(reuse)
                review['response']['verdict'] = verdict
                result = api.record_response_review(self.source, reuse['candidate_reference'], review)
                self.assertEqual(result['assessment_reference'], original['assessment_reference'])
                self.assertNotEqual(result['response_reference'], original['response_reference'])
                self._compare_legacy_draft(body, issues=('response-unsupported',) if verdict == 'unsupported' else ())
        self.fixture.event = first_event
        self.fixture.record()
        self.assertEqual(self._compare_legacy_draft(body)['response_reference'], original['response_reference'])

    def test_completion_review_after_new_input_retains_sources_but_current_application_checks_them(self):
        api = completion_assessment
        text = self.proof()
        candidate = self.prepare(response_text=text)
        review = self.response_review(candidate)
        api.record_response_review(self.source, candidate['candidate_reference'], review)
        original = self.observation.read_text()
        self.fixture.event = self.fixture.intake('What is the status?')
        self.fixture.record()
        self.observation.write_text('A later observation changed.')
        api.record_response_review(self.source, candidate['candidate_reference'], review)
        with self.assertRaises(api.CompletionAssessmentError) as changed:
            api.lookup_current_response(self.source, text)
        self.assertEqual(changed.exception.reason, 'source-changed')
        self.observation.write_text(original)
        self.assertEqual(api.lookup_current_proof(self.source, text).candidate['verified_at'], self.time)
        self.assertIsNone(self._source_stop(text)['response_reference'])
        current = api.prepare_response_review(self.source, response_text=text, source_paths=[],
                                              reuse_candidate=candidate['candidate_reference'])
        api.record_response_review(self.source, current['candidate_reference'], self.response_review(current))
        api.lookup_current_response(self.source, text)
        fixtures.ledger.record_turn(**self.fixture.coords, expected_input_event_id=self.fixture.event,
            intent_delta={'acceptance_criteria': [self.fixture.criterion(revision=2, summary='A changed condition')]})
        route = self.fixture.candidate()
        route['work_units'][0]['contract_revision'] = 2
        route['selected_criteria'][0]['contract_revision'] = 2
        self.fixture.record(route)
        with self.assertRaises(api.CompletionAssessmentError):
            api.lookup_current_response(self.source, text)

    def stored_candidate(self, receipt):
        api = completion_assessment
        core, root, _ = api._coordinates(self.source)
        with core._read_connection(root) as connection:
            return api._stored(connection, 'core_completion_candidates', receipt['candidate_reference'])

    def response_review(self, candidate):
        return dict(claims=self.claim_judgments(candidate), response=dict(
            binding_id=candidate['response_binding']['binding_id'], verdict='supported',
            source_ids=[candidate['sources'][0]['source_id']],
            rationale='The complete answer matches the original captured observation.'))

    def test_response_api_receipts_do_not_reinject_long_answer(self):
        api = completion_assessment
        body = self.proof() + '\n\n' + ('A detailed retained answer.\n' * 2000)
        candidate = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], verified_at=self.time)
        self.assertFalse('text' in candidate['response_binding'], 'prepare receipt echoed the answer')
        self.assertNotIn('proof', candidate)
        self.assertFalse(body in json.dumps(candidate), 'prepare receipt echoed the answer')
        recorded = api.record_response_review(self.source, candidate['candidate_reference'],
            self.response_review(candidate))
        self.assertEqual(recorded['status'], 'reviewed')
        self.assertFalse('response_text' in recorded, 'record receipt echoed the answer')
        core, root, _ = api._coordinates(self.source)
        with core._read_connection(root) as connection:
            original = api._stored(connection, 'core_completion_candidates', candidate['candidate_reference'])
        self.assertEqual(original['response_binding']['text'], body)
        api.lookup_current_response(self.source, body)

    def test_explanation_api_receipts_do_not_reinject_long_answer(self):
        api = completion_assessment
        route = self.fixture.candidate(units=())
        self.fixture.record(route)
        claim = 'The captured result shows the footer clear of the list.'
        body = claim + '\n' + ('Long explanation retained for a later comparison.\n' * 2000)
        candidate = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], claim_statements=[claim])
        self.assertFalse('text' in candidate['response_binding'], 'prepare receipt echoed the answer')
        recorded = api.record_response_review(self.source, candidate['candidate_reference'],
            self.response_review(candidate))
        self.assertFalse('response_text' in recorded, 'record receipt echoed the answer')
        self.assertEqual(self.stored_candidate(candidate)['response_binding']['text'], body)
        self.assertEqual(api.lookup_current_response(self.source, body)['candidate_reference'],
            candidate['candidate_reference'])

    def test_explanation_lookup_accepts_boundary_whitespace(self):
        route = self.fixture.candidate(units=())
        self.fixture.record(route)
        api = completion_assessment
        text = 'The captured result shows the footer clear of the list.'
        candidate = api.prepare_response_review(self.source, response_text=text,
            source_paths=[str(self.observation)], claim_statements=[text])
        api.record_response_review(self.source, candidate['candidate_reference'], dict(
            claims=self.claim_judgments(candidate), response=dict(
                binding_id=candidate['response_binding']['binding_id'], verdict='supported',
                source_ids=[candidate['sources'][0]['source_id']], rationale='The complete answer matches the source.')))
        api.lookup_current_response(self.source, text)
        api.lookup_current_response(self.source, text + '\n')

    def claim_judgments(self, candidate, verdict='supported'):
        return [dict(binding_id=b['binding_id'], verdict=verdict,
            source_ids=[candidate['sources'][0]['source_id']],
            rationale='Compare the stated footer position with the original captured observation.')
            for b in candidate['bindings']]

    def test_missing_explanation_review_does_not_require_a_completion_contract(self):
        route = self.fixture.candidate(units=())
        self.fixture.record(route)
        api = completion_assessment
        body = 'The retained email requests an invention proposal.'
        self.observation.write_text('Original email: please send an invention proposal.')
        self.source.pop('GHOST_ALICE_CORE_ROOT')
        candidate = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], claim_statements=[body])
        with self.assertRaises(api.CompletionAssessmentError) as missing:
            api.lookup_current_response(self.source, body)
        self.assertEqual(missing.exception.reason, 'response-assessment-required')
        api.record_response_review(self.source, candidate['candidate_reference'], dict(
            claims=self.claim_judgments(candidate), response=dict(
                binding_id=candidate['response_binding']['binding_id'], verdict='supported',
                source_ids=[candidate['sources'][0]['source_id']],
                rationale='The retained source supports the selected explanation.')))
        api.lookup_current_response(self.source, body)
        with self.assertRaises(api.CompletionAssessmentError) as changed:
            api.lookup_current_response(self.source, 'The review record was saved.')
        self.assertEqual(changed.exception.reason, 'response-assessment-required')

    def test_explanation_requires_claim_review_as_well_as_response_review(self):
        route = self.fixture.candidate(units=())
        self.fixture.record(route)
        api = completion_assessment
        body = 'The captured result shows the footer clear of the list.'
        candidate = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], claim_statements=[body])
        response = dict(binding_id=candidate['response_binding']['binding_id'],
            verdict='supported', source_ids=[candidate['sources'][0]['source_id']],
            rationale='The answer addresses the question in the input the response model is answering and makes no completion claim.')
        with self.assertRaises(api.CompletionAssessmentError):
            api.record_response_review(self.source, candidate['candidate_reference'],
                dict(claims=[], response=response))
        rejected = api.record_response_review(self.source, candidate['candidate_reference'],
            dict(claims=self.claim_judgments(candidate, 'unsupported'), response=response))
        self.assertEqual(rejected['status'], 'unsupported')
        self.assertNotIn('response_text', rejected)
        with self.assertRaises(api.CompletionAssessmentError):
            api.lookup_current_response(self.source, body)

    def test_explanation_claims_must_identify_actual_draft_statements(self):
        route = self.fixture.candidate(units=())
        self.fixture.record(route)
        api = completion_assessment
        for claims in (None, [], ['not in the draft'], ['footer', 'footer']):
            with self.subTest(claims=claims), self.assertRaises(api.CompletionAssessmentError):
                api.prepare_response_review(self.source, response_text='The footer is clear.',
                    source_paths=[str(self.observation)], claim_statements=claims)

    def test_explanation_review_survives_planning_changes_on_the_same_owned_input(self):
        api = completion_assessment
        route = self.fixture.candidate()
        self.fixture.record(route)
        body = 'The retained observation shows the footer clear of the list.'
        candidate = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], claim_statements=[body])
        stored_original = copy.deepcopy(self.stored_candidate(candidate))
        judgment = dict(binding_id=candidate['response_binding']['binding_id'], verdict='supported',
            source_ids=[candidate['sources'][0]['source_id']],
            rationale='The answer states only what the original footer observation records.')
        original = api.record_response_review(self.source, candidate['candidate_reference'],
            dict(claims=self.claim_judgments(candidate), response=judgment))

        for reason in ('Reconsider the next work decision while retaining the same reviewed result.',
                       'Register the same selection again with another reason.'):
            with self.subTest(reason=reason):
                changed = copy.deepcopy(route)
                changed['routing_surface'].update(reason=reason)
                self.fixture.record(changed)
                import native_completion
                result = native_completion.assess_native_completion(self.source, text=body)
                self.assertIsNone(result['body_issue'])
                retained = api.prepare_response_review(self.source, response_text=body,
                    source_paths=[str(self.observation)], claim_statements=[body])
                self.assertEqual(retained['candidate_reference'], candidate['candidate_reference'])
                self.assertEqual(self.stored_candidate(retained)['observed_at'], stored_original['observed_at'])
                self.assertEqual(self.stored_candidate(retained)['route'], stored_original['route'])
                self.assertEqual(api.record_response_review(self.source, retained['candidate_reference'],
                    dict(claims=self.claim_judgments(retained), response=judgment)), original)

        import json, os, subprocess, sys
        hook = Path(__file__).parent / 'claude_stop_verification_hook.py'
        stopped = subprocess.run([sys.executable, '-B', str(hook), '--platform', 'codex'],
            input=json.dumps(dict(session_id='current', last_assistant_message=body)),
            text=True, capture_output=True, check=True,
            env=dict(os.environ, **self.source, PYTHONDONTWRITEBYTECODE='1'))
        assert_stop_observation(self, json.loads(stopped.stdout))

        changed = copy.deepcopy(route)
        changed['selected_criteria'] = []
        self.fixture.record(changed)
        with self.assertRaises(api.CompletionAssessmentError):
            api.lookup_current_response(self.source, body)

    def test_changed_explanation_source_appends_review_without_replacing_original(self):
        route = self.fixture.candidate(units=())
        self.fixture.record(route)
        api = completion_assessment
        body = 'The captured result shows the footer clear of the list.\nThe list is visible.'

        def prepare():
            return api.prepare_response_review(self.source, response_text=body,
                source_paths=[str(self.observation)], claim_statements=[body])

        def review(candidate):
            return dict(claims=self.claim_judgments(candidate), response=dict(
                binding_id=candidate['response_binding']['binding_id'], verdict='supported',
                source_ids=[candidate['sources'][0]['source_id']],
                rationale='The complete answer reports the supplied footer observation.'))

        original = prepare()
        stored_original = self.stored_candidate(original)
        original_result = api.record_response_review(self.source,
            original['candidate_reference'], review(original))
        with fixtures.ledger._read_connection(self.fixture.root) as connection:
            original_record = api._stored(connection, 'core_completion_responses',
                original_result['response_reference'])
        self.observation.write_text(
            'Updated retained log: the captured Folders footer remains clear of the list.')
        with self.assertRaisesRegex(api.CompletionAssessmentError, 'changed'):
            api.lookup_current_response(self.source, body)
        updated = prepare()
        self.assertNotEqual(updated['candidate_reference'], original['candidate_reference'])
        self.assertNotEqual(updated['sources'], original['sources'])
        updated_result = api.record_response_review(self.source,
            updated['candidate_reference'], review(updated))
        self.assertEqual(api.lookup_current_response(self.source, body)['candidate_reference'],
            updated['candidate_reference'])
        self.assertEqual(api.lookup_current_response(self.source, body.replace('\n', '\r\n'))['candidate_reference'],
            updated['candidate_reference'])
        with self.assertRaises(api.CompletionAssessmentError) as changed:
            api.lookup_current_response(self.source, body.replace('\n', '  \r\n'))
        self.assertEqual(changed.exception.reason, 'response-assessment-required')
        self.assertNotEqual(updated_result['response_reference'], original_result['response_reference'])
        replacement = review(updated)
        replacement['response']['verdict'] = 'unsupported'
        with self.assertRaises(api.CompletionAssessmentError) as rejected:
            api.record_response_review(self.source, updated['candidate_reference'], replacement)
        self.assertEqual(rejected.exception.reason, 'assessment-conflict')
        with fixtures.ledger._read_connection(self.fixture.root) as connection:
            self.assertEqual(api._stored(connection, 'core_completion_candidates',
                original['candidate_reference']),
                stored_original)
            self.assertEqual(api._stored(connection, 'core_completion_responses',
                original_result['response_reference']), original_record)

    def test_fresh_explanation_review_without_completion_contract(self):
        route = self.fixture.candidate(units=())
        self.fixture.record(route)
        api = completion_assessment
        body = 'The retained log shows the adapter was rejected before execution.'
        self.observation.write_text('registered adapter hash mismatch. Adapter was not executed.')
        candidate = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], claim_statements=[body])
        stored_original = copy.deepcopy(self.stored_candidate(candidate))
        judgment = dict(binding_id=candidate['response_binding']['binding_id'], verdict='supported',
            source_ids=[candidate['sources'][0]['source_id']],
            rationale='The original log explicitly records rejection before adapter execution.')
        claims = [dict(binding_id=candidate['bindings'][0]['binding_id'], verdict='supported',
            source_ids=[candidate['sources'][0]['source_id']],
            rationale='The source explicitly records an adapter hash mismatch and no adapter execution.')]
        api.record_response_review(self.source, candidate['candidate_reference'], dict(claims=claims, response=judgment))
        repeated = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], claim_statements=[body])
        self.assertEqual(repeated['candidate_reference'], candidate['candidate_reference'])
        self.assertEqual(self.stored_candidate(repeated)['observed_at'], stored_original['observed_at'])
        api.record_response_review(self.source, repeated['candidate_reference'], dict(claims=claims, response=judgment))
        api.lookup_current_response(self.source, body)
        import native_completion
        result = native_completion.assess_native_completion(self.source, text=body)
        self.assertIsNone(result['body_issue'])
        import json, os, subprocess, sys
        hook = Path(__file__).parent / 'claude_stop_verification_hook.py'
        stopped = subprocess.run([sys.executable, '-B', str(hook), '--platform', 'codex'],
            input=json.dumps(dict(session_id='current', last_assistant_message=body)),
            text=True, capture_output=True, check=True,
            env=dict(os.environ, **self.source, PYTHONDONTWRITEBYTECODE='1'))
        assert_stop_observation(self, json.loads(stopped.stdout))
        with self.assertRaises(api.CompletionAssessmentError):
            api.lookup_current_response(self.source, body + ' All work is complete.')
        with self.assertRaises(api.CompletionAssessmentError):
            api.lookup_current_response(dict(self.source, GHOST_ALICE_SESSION_ID='foreign'), body)
        self.observation.write_text('changed source')
        with self.assertRaisesRegex(api.CompletionAssessmentError, 'changed'):
            api.lookup_current_response(self.source, body)
        self.observation.write_text('registered adapter hash mismatch. Adapter was not executed.')
        self.fixture.event = self.fixture.intake('A different question')
        self.fixture.record(route)
        with self.assertRaises(api.CompletionAssessmentError):
            api.lookup_current_response(self.source, body)

    def setUp(self):
        self.fixture = fixtures.ResponseRouteTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.summary = 'Fix the Folders tab footer covering other content or surfaces.'
        self.register_criterion()
        self.source = dict(GHOST_ALICE_CORE_ROOT=str(fixtures.ROOT),
            GHOST_ALICE_SESSION_INTENT_ROOT=str(self.fixture.root),
            GHOST_ALICE_PLATFORM='codex', GHOST_ALICE_SESSION_ID='current', CODEX_THREAD_ID='current')
        self.observation = Path(self.fixture.tmp.name) / 'observation.txt'
        self.observation.write_text('Folders footer no longer overlaps the list in the captured result.')
        self.time = '2026-10-10T16:20:10.253906+00:00'

    def register_criterion(self):
        self.fixture.event = self.fixture.intake()
        fixtures.ledger.record_turn(**self.fixture.coords, expected_input_event_id=self.fixture.event,
            intent_delta={'acceptance_criteria': [self.fixture.criterion(summary=self.summary)]})
        self.fixture.record()


    def proof(self, claim='폴더 탭의 푸터가 목록을 더 이상 가리지 않습니다.', declaration=None):
        # The test writes user-said as the response model's source claim; it does not authenticate a sender.
        return '\n'.join(['[completion-check]', '- acceptance-criteria:',
            '  - AC1: ' + (declaration or self.summary) + ' [source: user-said]',
            '- claim-evidence-map:', '  - claim: ' + claim, '    criterion: AC1',
            '    evidence: ' + str(self.observation), '    verdict: pass',
            '- unverified:', '  - none', '- evidence: original observation'])

    def prepare(self, proof=None, **kwargs):
        return completion_assessment.prepare_assessment(self.source, proof=proof or self.proof(),
            verified_at=self.time, source_paths=[str(self.observation)], **kwargs)

    def review(self, candidate, verdict='supported', rationale='The original observation shows the footer clear of the list.'):
        judgments = [dict(binding_id=b['binding_id'], verdict=verdict,
            source_ids=[candidate['sources'][0]['source_id']], rationale=rationale)
            for b in candidate['bindings']]
        return completion_assessment.record_assessment(self.source, candidate['candidate_reference'], judgments)

    def lookup(self, candidate, **kwargs):
        return completion_assessment.lookup_assessment(self.source, candidate['contract'], candidate['proof'],
            candidate['verified_at'], **kwargs)

    def test_original_footer_arm_mismatch_is_reviewed_unsupported(self):
        candidate = self.prepare(self.proof('Shoulder/body remain fixed; lower-arm motion is readable.',
                                           'Keep the writing arm between the body and file.'))
        self.assertEqual(candidate['bindings'][0]['criterion']['summary'], self.summary)
        self.review(candidate, 'unsupported', 'The claim concerns an arm, while AC1 requires a footer overlap fix.')
        assessment = self.lookup(candidate)
        self.assertEqual(completion_assessment.assessment_coverage(assessment, candidate['contract'],
            candidate['proof'], self.time), set())

    def test_translated_correct_claim_and_original_sources_are_supported(self):
        candidate = self.prepare()
        self.assertIn('Folders footer', __import__('source_reference').source_text(candidate['sources'][0]))
        self.review(candidate)
        self.assertEqual(completion_assessment.assessment_coverage(self.lookup(candidate), candidate['contract'],
            candidate['proof'], self.time), {('first', 1, 'AC1')})
        self.assertEqual(self.lookup(candidate).candidate['verified_at'], self.time)

    def test_missing_assessment_and_caller_verdict_are_not_coverage(self):
        candidate = self.prepare()
        with self.assertRaises(completion_assessment.CompletionAssessmentError) as caught:
            self.lookup(candidate)
        self.assertEqual(caught.exception.reason, 'assessment-required')
        with self.assertRaises(completion_assessment.CompletionAssessmentError):
            completion_assessment.assessment_coverage({'verdict': 'supported'}, candidate['contract'],
                candidate['proof'], self.time)

    def test_changed_proof_definition_or_time_cannot_borrow_review(self):
        candidate = self.prepare(); self.review(candidate)
        api = completion_assessment; assessment = self.lookup(candidate)
        for field in ('proof', 'contract', 'verified_at'):
            args = copy.deepcopy(candidate)
            if field == 'contract': args[field]['criteria'][0]['summary'] = 'Different requirement'
            else: args[field] += ' changed'
            with self.subTest(field=field), self.assertRaises(api.CompletionAssessmentError):
                api.assessment_coverage(assessment, args['contract'], args['proof'], args['verified_at'])

    def test_source_mutation_invalidates_review_and_historical_reuse_preserves_time(self):
        candidate = self.prepare()
        self.assertNotIn('capture_binding', candidate)
        self.assertNotIn('reuse_evidence', candidate)
        self.review(candidate)
        self.observation.write_text('Changed after original observation')
        with self.assertRaises(completion_assessment.CompletionAssessmentError) as caught:
            self.lookup(candidate)
        self.assertEqual(caught.exception.reason, 'source-changed')
        retained = completion_assessment.prepare_assessment(self.source, proof=self.proof('Corrected footer claim.'),
            verified_at=self.time, source_paths=[], reuse_candidate=candidate['candidate_reference'])
        self.assertEqual(retained['sources'], candidate['sources'])
        self.assertEqual(retained['verified_at'], self.time)
        with self.assertRaises(completion_assessment.CompletionAssessmentError) as unavailable:
            self.review(retained)
        self.assertEqual(unavailable.exception.reason, 'source-changed')

    def test_later_input_preserves_original_review_but_foreign_owner_cannot_record(self):
        candidate = self.prepare()
        self.fixture.intake('Changed input')
        self.review(candidate)
        self.lookup(candidate)
        foreign = dict(self.source, GHOST_ALICE_SESSION_ID='foreign')
        with self.assertRaises(completion_assessment.CompletionAssessmentError):
            completion_assessment.record_assessment(foreign, candidate['candidate_reference'], [])

    def test_unconnected_or_duplicate_judgment_and_rewrite_fail_closed(self):
        candidate = self.prepare()
        judgment = dict(binding_id=candidate['bindings'][0]['binding_id'], verdict='supported',
                        source_ids=['invented'], rationale='Footer is clear')
        with self.assertRaises(completion_assessment.CompletionAssessmentError):
            completion_assessment.record_assessment(self.source, candidate['candidate_reference'], [judgment])
        self.review(candidate)
        with self.assertRaises(completion_assessment.CompletionAssessmentError):
            self.review(candidate, 'unsupported', 'Attempt to rewrite review')
        with fixtures.ledger.storage_transaction(self.fixture.root) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM core_completion_assessments")

    def test_lookup_does_not_require_current_route_or_create_state(self):
        candidate = self.prepare(); self.review(candidate)
        self.fixture.intake('Only report original evidence')
        before = fixtures.ledger.read_session_state(**self.fixture.coords)
        self.assertTrue(self.lookup(candidate))
        self.assertEqual(before, fixtures.ledger.read_session_state(**self.fixture.coords))

    def test_unavailable_review_keeps_the_criterion_out_of_coverage(self):
        candidate = self.prepare(); self.review(candidate, 'unavailable', 'The original observation is inconclusive.')
        self.assertEqual(completion_assessment.assessment_coverage(self.lookup(candidate), candidate['contract'],
            candidate['proof'], self.time), set())

    def test_core_review_api_exposes_no_correction_or_archive_entry_points(self):
        import inspect
        api = completion_assessment
        for name in ('authorize_correction', 'assessed_definitions', 'assessment_definitions',
                     'assessment_capture_binding', 'assessment_rejections', 'assessment_reviewed',
                     'lookup_publication_assessment'):
            self.assertFalse(hasattr(api, name), name)
        for function in (api.prepare_assessment, api.prepare_response_review):
            self.assertNotIn('reuse_evidence', inspect.signature(function).parameters, function.__name__)

    def test_current_proof_lookup_accepts_boundary_whitespace_and_preserves_raw_proof(self):
        candidate = self.prepare(); self.review(candidate)
        actual = completion_assessment.lookup_current_proof(self.source, '\n' + candidate['proof'] + '\n')
        self.assertEqual(actual.candidate['proof'], candidate['proof'])
        with self.assertRaises(completion_assessment.CompletionAssessmentError):
            completion_assessment.lookup_current_proof(self.source, candidate['proof'].replace('criterion: AC1', 'criterion: AC2'))

    def test_line_end_spacing_preserves_completion_proof_through_stop(self):
        api = completion_assessment
        body = 'The footer is clear.\n\n' + self.proof()
        receipt = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], verified_at=self.time)
        api.record_response_review(self.source, receipt['candidate_reference'], self.response_review(receipt))
        original = self.stored_candidate(receipt)
        self.assertEqual(original['response_binding']['text'], body)
        delivered = '\n'.join(line + '  ' if line.startswith(('    criterion:', '    evidence:')) else line
                              for line in body.split('\n'))
        self.assertNotEqual(delivered, body)
        for text in (delivered, delivered.replace('\n', '\r\n')):
            with self.subTest(crlf='\r\n' in text):
                actual = api.lookup_current_response(self.source, text)
                self.assertEqual(actual.candidate['proof'], original['proof'])
                self.assertEqual(actual.candidate['proof_digest'], original['proof_digest'])
        hook = Path(__file__).with_name('claude_stop_verification_hook.py')
        stopped = subprocess.run([sys.executable, '-B', str(hook), '--platform', 'codex'],
            input=json.dumps(dict(session_id='current', last_assistant_message=delivered)),
            text=True, capture_output=True, check=True,
            env=dict(os.environ, **self.source, PYTHONDONTWRITEBYTECODE='1'))
        assert_stop_observation(self, json.loads(stopped.stdout))
        self.assertEqual(self.stored_candidate(receipt), original)
        with self.assertRaises(api.CompletionAssessmentError):
            api.lookup_current_response(self.source, delivered.replace('    criterion:', '     criterion:'))

    def test_completion_does_not_reuse_a_review_for_changed_markdown_outside_the_proof(self):
        api = completion_assessment
        text = 'Code:\n\n    value \n\nSummary\nNext line.\n\n' + self.proof()
        receipt = api.prepare_response_review(self.source, response_text=text,
            source_paths=[str(self.observation)], verified_at=self.time)
        api.record_response_review(self.source, receipt['candidate_reference'], self.response_review(receipt))
        api.lookup_current_response(self.source, text.replace('\n', '\r\n'))
        for changed in ('    ' + text, text.replace('value ', 'value'), text.replace('Summary', 'Summary  '),
                        text + '\u00a0', text.replace('    criterion: AC1\n', '    criterion: AC1\u00a0\n')):
            with self.subTest(changed=changed), self.assertRaises(api.CompletionAssessmentError):
                api.lookup_current_response(self.source, changed)

    def test_explanation_lookup_preserves_whitespace_apart_from_line_endings(self):
        self.fixture.record(self.fixture.candidate(units=()))
        api = completion_assessment
        first = 'The footer is clear.'
        body = first + '\nThe list is visible.'
        receipt = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], claim_statements=[first])
        api.record_response_review(self.source, receipt['candidate_reference'], self.response_review(receipt))
        reviewed = api.lookup_current_response(self.source, body.replace('\n', '\r\n'))
        self.assertEqual(reviewed['candidate_reference'], receipt['candidate_reference'])
        for changed in (body.replace('\n', '  \n'), body.replace('\n', '\t\r\n'),
                        body.replace('\n', '\n '), body.replace('\n', '\n\n'),
                        body.replace('is clear', 'was clear'), body.replace('The list', 'The  list')):
            with self.subTest(changed=changed), self.assertRaises(api.CompletionAssessmentError):
                api.lookup_current_response(self.source, changed)

    def test_explanation_prefers_its_own_review_when_line_endings_match_another(self):
        self.fixture.record(self.fixture.candidate(units=()))
        api = completion_assessment
        first = 'The footer is clear.'
        reviews = {}
        for end in ('\n', '\r\n'):
            body = first + end + end + 'The list is visible.'
            receipt = api.prepare_response_review(self.source, response_text=body,
                source_paths=[str(self.observation)], claim_statements=[first])
            api.record_response_review(self.source, receipt['candidate_reference'], self.response_review(receipt))
            reviews[body] = receipt['candidate_reference']
        for body, reference in reviews.items():
            with self.subTest(body=body):
                self.assertEqual(api.lookup_current_response(self.source, body)['candidate_reference'], reference)
        with self.assertRaises(api.CompletionAssessmentError) as ambiguous:
            api.lookup_current_response(self.source, first + '\r\n\nThe list is visible.')
        self.assertEqual(ambiguous.exception.reason, 'response-unbound')

    def test_line_endings_cannot_select_between_direct_and_reused_explanation_reviews(self):
        api = completion_assessment
        first = 'The footer is clear.'
        direct = first + '\n\nThe list is visible.'
        reused = first + '\r\n\r\nThe list is visible.'
        receipt = api.prepare_response_review(self.source, response_text=direct,
            source_paths=[str(self.observation)], claim_statements=[first])
        api.record_response_review(self.source, receipt['candidate_reference'], self.response_review(receipt))
        proof = self.prepare()
        self.review(proof)
        retained = api.prepare_response_review(self.source, response_text=reused, source_paths=[],
            reuse_candidate=proof['candidate_reference'])
        judgment = self.response_review(retained)
        judgment['response']['verdict'] = 'unsupported'
        api.record_response_review(self.source, retained['candidate_reference'], judgment)

        self.assertEqual(api.lookup_current_response(self.source, direct)['candidate_reference'],
                         receipt['candidate_reference'])
        with self.assertRaises(api.CompletionAssessmentError) as rejected:
            api.lookup_current_response(self.source, reused)
        self.assertEqual(rejected.exception.reason, 'response-unsupported')
        with self.assertRaises(api.CompletionAssessmentError) as ambiguous:
            api.lookup_current_response(self.source, first + '\r\n\nThe list is visible.')
        self.assertEqual(ambiguous.exception.reason, 'response-unbound')

    def check_draft_pair(self, drafts, third, *, supported, order, options, ambiguous):
        """One compatible review may cover presentation differences. Two require the original."""
        api = completion_assessment
        stored = {}
        for index in order:
            text = drafts[index]
            candidate = api.prepare_response_review(self.source, response_text=text, **options)
            review = self.response_review(candidate)
            if index != supported:
                review['response'].update(verdict='unsupported', rationale='This draft overstates the observation.')
            result = api.record_response_review(self.source, candidate['candidate_reference'], review)
            self.assertEqual(result['status'], 'reviewed' if index == supported else 'unsupported')
            self.assertEqual(api.record_response_review(self.source, candidate['candidate_reference'], review), result)
            original = self.stored_candidate(candidate)
            self.assertEqual(original['response_binding']['text'], text)
            stored[index] = candidate, original
            if len(stored) == 1:
                self._compare_legacy_draft(third, issues=() if index == supported else ('response-unsupported',))
        for index, text in enumerate(drafts):
            with self.subTest(delivered=index):
                self._compare_legacy_draft(text, issues=() if index == supported else ('response-unsupported',))
                candidate, original = stored[index]
                self.assertEqual(self.stored_candidate(candidate), original)
        self._compare_legacy_draft(third, issues=(ambiguous,))

    def test_legacy_lookup_identifies_complete_drafts_before_comparing_proof_boundaries(self):
        for shape in ('proof', 'prose', 'windows'):
            for supported in (0, 1):
                for order in ((0, 1), (1, 0)):
                    with self.subTest(shape=shape, supported=supported, order=order):
                        proof = self.proof() if (shape, supported, order) == ('proof', 0, (0, 1)) else self.proof(
                            f'The footer is visible in observation {shape}-{supported}-{order[0]}.')
                        body = proof + '\n\nThe footer is visible.' if shape == 'prose' else proof
                        drafts = (body, body + '\n')
                        if shape == 'windows':
                            drafts = (body + '\n', body.replace('\n', '\r\n') + '\r\n')
                        self.check_draft_pair(drafts, body + '\n\n', supported=supported, order=order,
                            ambiguous='response-assessment-required' if shape == 'prose' else 'assessment-required',
                            options=dict(source_paths=[str(self.observation)], verified_at=self.time))

    def test_legacy_lookup_identifies_direct_and_reused_explanations_by_the_complete_draft(self):
        proof = self.prepare()
        self.review(proof)
        for kind in ('direct', 'reuse'):
            for supported in (0, 1):
                for order in ((0, 1), (1, 0)):
                    with self.subTest(kind=kind, supported=supported, order=order):
                        body = f'The footer is visible in observation {kind}-{supported}-{order[0]}.'
                        options = (dict(source_paths=[str(self.observation)], claim_statements=[body])
                                   if kind == 'direct' else dict(source_paths=[], reuse_candidate=proof['candidate_reference']))
                        self.check_draft_pair((body, body + '\n'), body + '\n\n',
                            supported=supported, order=order, options=options, ambiguous='response-unbound')

    def test_legacy_lookup_authenticates_only_the_identified_drafts_whole_answer_judgments(self):
        api = completion_assessment
        proof = self.prepare()
        self.review(proof)
        damaged = []
        damaged_retries = []
        retries = []
        for kind in ('completion', 'direct', 'reuse'):
            body = f'The footer is visible in the {kind} example.'
            if kind == 'completion':
                body = self.proof() + '\n\n' + body
                options = dict(source_paths=[str(self.observation)], verified_at=self.time)
            elif kind == 'direct':
                options = dict(source_paths=[str(self.observation)], claim_statements=[body])
            else:
                options = dict(source_paths=[], reuse_candidate=proof['candidate_reference'])
            for text in (body, body + '\n'):
                candidate = api.prepare_response_review(self.source, response_text=text, **options)
                review = self.response_review(candidate)
                record = api.record_response_review(self.source, candidate['candidate_reference'], review)
                if text == body:
                    damaged.append((body, record['response_reference']))
                    damaged_retries.append((candidate, review))
                else:
                    retries.append((candidate, review, record))
        with fixtures.ledger.storage_transaction(self.fixture.root) as db:
            db.execute('DROP TRIGGER core_completion_responses_update')
            for _, reference in damaged:
                db.execute("""UPDATE core_completion_responses SET payload_json=json_set(
                    payload_json, '$.judgment.rationale', 'changed bytes') WHERE reference=?""", (reference,))
        for body, _ in damaged:
            with self.subTest(body=body):
                self._compare_legacy_draft(body, issues=('assessment-invalid',))
                self._compare_legacy_draft(body + '\n')
        for candidate, review, record in retries:
            with self.subTest(retry=record['response_reference']):
                self.assertEqual(api.record_response_review(self.source, candidate['candidate_reference'], review),
                                 record)
        for candidate, review in damaged_retries:
            with self.subTest(damaged=candidate['candidate_reference']):
                with self.assertRaises(api.CompletionAssessmentError) as error:
                    api.record_response_review(self.source, candidate['candidate_reference'], review)
                self.assertEqual(error.exception.reason, 'assessment-invalid')

    def test_a_changed_candidate_reference_cannot_free_an_immutable_answer_for_replacement(self):
        api = completion_assessment
        body = self.proof() + '\n\nOne observation.'
        options = dict(source_paths=[str(self.observation)], verified_at=self.time)
        original = api.prepare_response_review(self.source, response_text=body, **options)
        review = self.response_review(original)
        recorded = api.record_response_review(self.source, original['candidate_reference'], review)
        other = api.prepare_response_review(self.source, response_text=body + '\n', **options)
        with fixtures.ledger.storage_transaction(self.fixture.root) as db:
            db.execute('DROP TRIGGER core_completion_responses_update')
            db.execute("""UPDATE core_completion_responses SET payload_json=json_set(
                payload_json, '$.candidate_reference', ?) WHERE reference=?""",
                (other['candidate_reference'], recorded['response_reference']))
        review['response']['verdict'] = 'unsupported'
        with self.assertRaises(api.CompletionAssessmentError) as damaged:
            api.record_response_review(self.source, original['candidate_reference'], review)
        self.assertEqual(damaged.exception.reason, 'assessment-invalid')

    def test_recording_a_distinct_draft_does_not_replace_a_legacy_review(self):
        api = completion_assessment
        text = '    Summary\n\n' + self.proof() + '\n\nNotes.\u00a0'
        options = dict(source_paths=[str(self.observation)], verified_at=self.time)
        receipt = api.prepare_response_review(self.source, response_text=text, **options)
        review = self.response_review(receipt)
        original = api.record_response_review(self.source, receipt['candidate_reference'], review)
        # Recreate the old index entry. The authenticated payload and its digest are unchanged.
        legacy = api.json_digest(dict(assessment_reference=original['assessment_reference'], body=text.strip()))
        with fixtures.ledger.storage_transaction(self.fixture.root) as db:
            db.execute('DROP TRIGGER core_completion_responses_update')
            db.execute('UPDATE core_completion_responses SET lookup_key=? WHERE reference=?',
                       (legacy, original['response_reference']))
        self._compare_legacy_draft(text)
        self.assertIsNone(self._compare_legacy_draft(text.strip())['response_reference'])
        changed = api.prepare_response_review(self.source, response_text=text.strip(), **options)
        rejected = self.response_review(changed)
        rejected['response']['verdict'] = 'unsupported'
        api.record_response_review(self.source, changed['candidate_reference'], rejected)
        self.assertEqual(api.record_response_review(self.source, receipt['candidate_reference'], review), original)
        self._compare_legacy_draft(text)
        self._compare_legacy_draft(text.strip(), issues=('response-unsupported',))
        with self.assertRaises(api.CompletionAssessmentError) as conflict:
            api.record_response_review(self.source, changed['candidate_reference'], self.response_review(changed))
        self.assertEqual(conflict.exception.reason, 'assessment-conflict')

    def test_rejected_answer_retains_only_its_own_claim_verdicts(self):
        import native_completion
        api = completion_assessment
        plain = self.proof()
        for text, verdict in ((plain, 'supported'), (plain + '\n', 'unsupported')):
            candidate = api.prepare_response_review(self.source, response_text=text,
                source_paths=[str(self.observation)], verified_at=self.time)
            review = self.response_review(candidate)
            review['claims'][0]['verdict'] = verdict
            review['response']['verdict'] = 'unsupported'
            api.record_response_review(self.source, candidate['candidate_reference'], review)
        for text, verdict in ((plain, 'supported'), (plain + '\n', 'unsupported')):
            observation = native_completion.assess_native_completion(self.source, text=text)
            self.assertTrue(observation['body_issue'].startswith('response-unsupported'))
            self.assertEqual([row['verdict'] for row in observation['claim_judgments']], [verdict])

    def test_previous_selection_cannot_lend_a_completion_draft_to_the_current_review(self):
        api = completion_assessment
        for supported in (0, 1):
            with self.subTest(supported=supported):
                self.fixture.record(self.fixture.candidate(units=('first',)))
                body = self.proof() if not supported else self.proof('The footer remains visible.')
                options = dict(source_paths=[str(self.observation)], verified_at=self.time)
                first = api.prepare_response_review(self.source, response_text=body, **options)
                review = self.response_review(first)
                review['response']['verdict'] = 'unsupported' if supported else 'supported'
                api.record_response_review(self.source, first['candidate_reference'], review)
                fixtures.ledger.record_turn(**self.fixture.coords, expected_input_event_id=self.fixture.event,
                    intent_delta={'acceptance_criteria': [self.fixture.criterion('second', summary=self.summary)]})
                self.fixture.record(self.fixture.candidate(units=('second',)))
                second = api.prepare_response_review(self.source, response_text=body + '\n', **options)
                review = self.response_review(second)
                review['response']['verdict'] = 'supported' if supported else 'unsupported'
                api.record_response_review(self.source, second['candidate_reference'], review)
                expected = () if supported else ('response-unsupported',)
                self._compare_legacy_draft(body + '\n', issues=expected)
                self.assertIsNone(self._compare_legacy_draft(body)['response_reference'])
                self.fixture.event = self.fixture.intake('Report the same observation.')
                self.fixture.record(self.fixture.candidate(units=('second',)))
                self.assertIsNone(self._compare_legacy_draft(body)['response_reference'])
                repeated = api.prepare_response_review(self.source, response_text=body + '\n', source_paths=[],
                                                       reuse_candidate=second['candidate_reference'])
                api.record_response_review(self.source, repeated['candidate_reference'], review)
                # The other input's exact text cannot block this input's own line-ending substitution.
                self._compare_legacy_draft(body, issues=expected)

    def test_direct_explanation_retry_preserves_unicode_whitespace_and_one_review(self):
        api = completion_assessment
        for suffix in ('\u00a0', '\u202f', '\u2003'):
            with self.subTest(suffix=suffix):
                text = 'The footer is visible.' + suffix
                options = dict(response_text=text, source_paths=[str(self.observation)], claim_statements=[text])
                first = api.prepare_response_review(self.source, **options)
                api.record_response_review(self.source, first['candidate_reference'], self.response_review(first))
                retry = api.prepare_response_review(self.source, **options)
                self.assertEqual(retry['candidate_reference'], first['candidate_reference'])
                self._compare_legacy_draft(text)

    def test_field_padding_ends_at_the_proof_boundary_and_survives_internal_blank_lines(self):
        api = completion_assessment
        for form in ('blank', 'indented', 'nested', 'prose'):
            with self.subTest(form=form):
                body = self.proof(f'The footer is visible in the {form} example.')
                if form == 'blank':
                    body = body.replace('- claim-evidence-map:', '\n- claim-evidence-map:')
                elif form == 'indented':
                    body = body.replace('  - ', '    - ')
                elif form == 'nested':
                    body = body.replace('    criterion: AC1', '\n    criterion: AC1')
                else:
                    body += '\nevidence: prose  \nNext line.'
                candidate = api.prepare_response_review(self.source, response_text=body,
                    source_paths=[str(self.observation)], verified_at=self.time)
                api.record_response_review(self.source, candidate['candidate_reference'], self.response_review(candidate))
                self._compare_legacy_draft(body)
                if form == 'prose':
                    self.assertIsNone(self._compare_legacy_draft(body.replace('prose  ', 'prose'))['response_reference'])
                else:
                    self._compare_legacy_draft(body.replace('criterion: AC1\n', 'criterion: AC1  \n'))

    def test_opposite_reviews_of_prose_line_endings_and_proof_field_padding(self):
        original = 'The footer is clear.\n\n' + self.proof()
        options = dict(source_paths=[str(self.observation)], verified_at=self.time)
        self.check_draft_pair((original, original.replace('\n\n', '\r\n\r\n')),
            original.replace('\n\n', '\r\n\n'), supported=0, order=(0, 1),
            options=options, ambiguous='response-assessment-required')
        proof = self.proof('Observation with padded fields.')
        self.check_draft_pair((proof, proof.replace('AC1\n', 'AC1  \n')), proof.replace('AC1\n', 'AC1\t\n'),
            supported=0, order=(0, 1), options=options, ambiguous='assessment-required')

    def test_only_proof_fields_lose_padding_when_code_follows_a_blank_line(self):
        api = completion_assessment
        proof = self.proof().replace('  - none', '  none')
        code = '\n\n    evidence: code  \n    - item  \n'
        body = proof + code
        receipt = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], verified_at=self.time)
        api.record_response_review(self.source, receipt['candidate_reference'], self.response_review(receipt))
        self._compare_legacy_draft(body)
        with self.subTest(field='none'):
            self._compare_legacy_draft(body.replace('  none\n', '  none  \n'))
        for token in ('code', 'item'):
            with self.subTest(token=token):
                self.assertIsNone(self._compare_legacy_draft(body.replace(token + '  ', token))['response_reference'])
        self.assertEqual(self.stored_candidate(receipt)['proof'], proof)

    def test_legacy_proof_with_indented_code_is_still_bound_to_the_complete_answer(self):
        import completion_check_validator as parser
        api = completion_assessment
        body = self.proof() + '\n\n    a = 1  '
        with mock.patch.object(parser, '_proof_end', side_effect=lambda lines, marker: len(lines)):
            receipt = api.prepare_response_review(self.source, response_text=body,
                source_paths=[str(self.observation)], verified_at=self.time)
            api.record_response_review(self.source, receipt['candidate_reference'], self.response_review(receipt))
        self.assertEqual(self.stored_candidate(receipt)['proof'], body)
        self._compare_legacy_draft(body)
        self.assertIsNone(self._compare_legacy_draft(body.rstrip())['response_reference'])
        self.assertEqual(api.lookup_current_response(self.source, body).candidate['proof_digest'], api.text_digest(body))

    def test_independent_verdicts_for_terminal_field_spaces_and_tabs(self):
        for suffix in (' ', '\t'):
            for supported in (0, 1):
                for order in ((0, 1), (1, 0)):
                    with self.subTest(suffix=suffix, supported=supported, order=order):
                        proof = self.proof(f'Observation {ord(suffix)}-{supported}-{order[0]}.')
                        self.check_draft_pair((proof, proof + suffix), proof + ' \t',
                            supported=supported, order=order, ambiguous='assessment-required',
                            options=dict(source_paths=[str(self.observation)], verified_at=self.time))

    def test_line_ending_conversion_keeps_the_only_matching_complete_answers_proof(self):
        api = completion_assessment
        for supported in (False, True):
            with self.subTest(supported=supported):
                proof = self.proof(f'The footer is clear in observation {supported}.')
                first = 'Intro\n\n' + proof
                delivered = first.replace('\n', '\r\n')
                other = delivered.replace('Intro', 'Other')
                expected = () if supported else ('response-unsupported',)
                for text in (first, other):
                    receipt = api.prepare_response_review(self.source, response_text=text,
                        source_paths=[str(self.observation)], verified_at=self.time)
                    review = self.response_review(receipt)
                    if (text == first) != supported:
                        review['response']['verdict'] = 'unsupported'
                    api.record_response_review(self.source, receipt['candidate_reference'], review)
                    self._compare_legacy_draft(delivered, issues=expected)
                self._compare_legacy_draft(other, issues=('response-unsupported',) if supported else ())
                if supported:
                    self.assertEqual(api.lookup_current_response(self.source, delivered).candidate['proof'], proof)

    def test_control_marker_spacing_preserves_original_review_through_stop(self):
        import json, os, subprocess, sys
        api = completion_assessment
        body = 'The recorded observation supports this result.\n\n' + self.proof()
        candidate = api.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.observation)], verified_at=self.time)
        api.record_response_review(self.source, candidate['candidate_reference'], dict(
            claims=self.claim_judgments(candidate), response=dict(
                binding_id=candidate['response_binding']['binding_id'], verdict='supported',
                source_ids=[candidate['sources'][0]['source_id']],
                rationale='The complete answer is limited to the original observation.')))
        delivered = body.replace('[completion-check]\n', '[completion-check]\n\n', 1)
        for text in (body, delivered):
            with self.subTest(text=text):
                actual = api.lookup_current_response(self.source, text)
                self.assertEqual(actual.candidate['proof'], self.stored_candidate(candidate)['proof'])
                self.assertEqual(actual.candidate['proof_digest'], self.stored_candidate(candidate)['proof_digest'])
                self.assertEqual(actual.candidate['sources'], self.stored_candidate(candidate)['sources'])
                self.assertEqual(actual.candidate['verified_at'], self.time)
        hook = Path(__file__).parent / 'claude_stop_verification_hook.py'
        stopped = subprocess.run([sys.executable, '-B', str(hook), '--platform', 'codex'],
            input=json.dumps(dict(session_id='current', last_assistant_message=delivered)),
            text=True, capture_output=True, check=True,
            env=dict(os.environ, **self.source, PYTHONDONTWRITEBYTECODE='1'))
        assert_stop_observation(self, json.loads(stopped.stdout))
        for changed in (delivered.replace('criterion: AC1', 'criterion: AC2'),
                        delivered.replace('verdict: pass', 'verdict: fail'),
                        delivered.replace('original observation', 'different observation'),
                        delivered.replace('supports this result', 'supports every task'),
                        delivered.replace('  - claim:', '\n  - claim:', 1)):
            with self.subTest(changed=changed), self.assertRaises(api.CompletionAssessmentError):
                api.lookup_current_response(self.source, changed)
        spaced = api.prepare_response_review(self.source, response_text=delivered,
            source_paths=[str(self.observation)], verified_at=self.time)
        api.record_response_review(self.source, spaced['candidate_reference'], dict(
            claims=self.claim_judgments(spaced), response=dict(
                binding_id=spaced['response_binding']['binding_id'], verdict='supported',
                source_ids=[spaced['sources'][0]['source_id']],
                rationale='The same observation supports this independently recorded draft.')))
        for text, original in ((body, candidate), (delivered, spaced)):
            with self.subTest(exact=text):
                self.assertEqual(api.lookup_current_response(self.source, text).candidate['proof_digest'],
                    self.stored_candidate(original)['proof_digest'])
        self.observation.write_text('The original observation has changed.')
        with self.assertRaises(api.CompletionAssessmentError):
            api.lookup_current_response(self.source, delivered)

    def test_exact_proof_cannot_choose_a_review_for_a_different_complete_draft(self):
        api = completion_assessment
        proof = self.proof()
        other = proof.replace('    criterion: AC1\n', '    criterion: AC1  \n')
        first = 'Summary\n\n' + proof
        second = 'Summary  \n\n' + other
        for body, verdict in ((first, 'supported'), (second, 'unsupported')):
            receipt = api.prepare_response_review(self.source, response_text=body,
                source_paths=[str(self.observation)], verified_at=self.time)
            review = self.response_review(receipt)
            review['response']['verdict'] = verdict
            api.record_response_review(self.source, receipt['candidate_reference'], review)
        self.assertEqual(api.lookup_current_response(self.source, first).candidate['proof'], proof)
        with self.assertRaises(api.CompletionAssessmentError) as rejected:
            api.lookup_current_response(self.source, second)
        self.assertEqual(rejected.exception.reason, 'response-unsupported')
        for mixed in ('Summary  \n\n' + proof, 'Summary\t\n\n' + proof, 'Summary\n\n' + other):
            with self.subTest(summary=mixed[:12]):
                with self.assertRaises(api.CompletionAssessmentError) as ambiguous:
                    api.lookup_current_response(self.source, mixed)
                self.assertEqual(ambiguous.exception.reason, 'response-assessment-required')

    def test_final_block_extraction_does_not_digest_summary_as_original_proof(self):
        import completion_check_validator as parser
        proof = self.proof()
        self.assertEqual(parser.extract_original_proof(proof + '\n\nThe footer is fixed.').strip(), proof)
        for prefix in ('```text\n' + proof + '\n```\n\n', '> [completion-check]\n> example only\n\n'):
            answer = prefix + proof + '\n\nThe footer is fixed.'
            self.assertIsNone(parser.validate_completion_text(answer, require_completion_check=True))
            self.assertEqual(parser.extract_original_proof(answer), proof)
        crlf = proof.replace('\n', '\r\n')
        self.assertEqual(parser.extract_original_proof(crlf + '\r\n\r\nSummary.'), crlf)
        with self.assertRaises(ValueError):
            parser.extract_original_proof('```text\n' + proof + '\n```')
        with self.assertRaises(ValueError):
            parser.extract_original_proof(proof + '\n' + proof)
        partial = proof.replace('[completion-check]', '[partial-check]\n- scope: partial')
        partial = partial.replace('  - none', '  - AC1: pending')
        partial = partial.replace('    evidence:', '    evidence: explained the literal [completion-check] marker;')
        self.assertEqual(parser.parse_original_completion_evidence(partial, allow_partial=True)['scope'], 'partial')

    def test_partial_unverified_condition_never_becomes_supported_coverage(self):
        proof = self.proof().replace('[completion-check]', '[partial-check]\n- scope: partial').replace('  - none', '  - AC1: unresolved')
        candidate = self.prepare(proof); self.review(candidate)
        self.assertEqual(completion_assessment.assessment_coverage(self.lookup(candidate), candidate['contract'], proof, self.time), set())

    def test_current_proof_resolves_one_selected_unit_and_rejects_ambiguity(self):
        fixtures.ledger.record_turn(**self.fixture.coords, expected_input_event_id=self.fixture.event,
            intent_delta={'acceptance_criteria': [self.fixture.criterion('second')]})
        self.fixture.record(self.fixture.candidate(units=('first', 'second')))
        candidate = self.prepare(work_unit_id='first'); self.review(candidate)
        try:
            actual = completion_assessment.lookup_current_proof(self.source, candidate['proof'])
        except completion_assessment.CompletionAssessmentError as exc:
            self.fail('One reviewed selected unit must resolve: ' + str(exc))
        self.assertEqual(actual.candidate['contract']['work_unit_id'], 'first')
        other = self.prepare(work_unit_id='second')
        self.review(other, 'unsupported', 'This proof does not establish the second condition.')
        with self.assertRaises(completion_assessment.CompletionAssessmentError):
            completion_assessment.lookup_current_proof(self.source, candidate['proof'])

    def test_supported_honest_failure_is_reviewable_but_never_pass_coverage(self):
        from completion_check_validator import parse_original_completion_evidence
        proof = self.proof('The footer still covers the list.').replace('verdict: pass', 'verdict: fail')
        self.observation.write_text('The footer still covers the list.')
        try:
            candidate = self.prepare(proof)
        except completion_assessment.CompletionAssessmentError as exc:
            self.fail('A structurally valid honest failure must be reviewable: ' + str(exc))
        self.review(candidate, rationale='The original observation supports the reported footer failure.')
        self.assertEqual(completion_assessment.assessment_coverage(self.lookup(candidate), candidate['contract'], proof, self.time), set())
        with self.assertRaises(ValueError):
            parse_original_completion_evidence(proof, allow_partial=True)

    def test_response_candidate_exposes_exact_body_and_requires_explicit_judgment(self):
        body = self.proof() + '\n\nThe footer correction is verified.'
        candidate = self.prepare(response_text=body)
        self.assertEqual(candidate['response_binding']['text'], body)
        with self.assertRaises(completion_assessment.CompletionAssessmentError) as caught:
            self.review(candidate)
        self.assertEqual(caught.exception.reason, 'response-assessment-required')
        with self.assertRaises(completion_assessment.CompletionAssessmentError):
            self.lookup(candidate)

    def test_response_cannot_substitute_a_different_proof(self):
        with self.assertRaises(completion_assessment.CompletionAssessmentError) as caught:
            self.prepare(response_text=self.proof('The cloud rollout is complete.'))
        self.assertEqual(caught.exception.reason, 'proof-invalid')

    def test_response_cannot_replace_original_observation_at_original_time(self):
        original = self.prepare(); self.review(original)
        self.observation.write_text('A different and later result.')
        candidate = self.prepare(response_text=self.proof() + '\n\nNew result.')
        judgments = [dict(binding_id=b['binding_id'], verdict='supported',
            source_ids=[candidate['sources'][0]['source_id']], rationale='Later observation.')
            for b in candidate['bindings']]
        response = dict(judgments[0], binding_id=candidate['response_binding']['binding_id'])
        with self.assertRaises(completion_assessment.CompletionAssessmentError) as caught:
            completion_assessment.record_assessment(self.source, candidate['candidate_reference'], judgments,
                response_judgment=response)
        self.assertEqual(caught.exception.reason, 'assessment-conflict')


if __name__ == '__main__':
    unittest.main()

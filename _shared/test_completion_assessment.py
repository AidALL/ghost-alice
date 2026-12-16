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

    def assessment_cli(self, *args):
        # Reject locale-default file I/O even on UTF-8 hosts, and start stdout in CP949.
        script = Path(__file__).with_name('completion_assessment.py')
        run = subprocess.run([sys.executable, '-B', '-X', 'warn_default_encoding',
            '-W', 'error::EncodingWarning', str(script), *args], capture_output=True,
            env=dict(os.environ, **self.source, PYTHONUTF8='0', PYTHONIOENCODING='cp949'))
        self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))
        return json.loads(run.stdout.decode('utf-8'))

    def test_cli_reads_utf8_response_claims_and_judgment_files(self):
        claim = '폴더 탭의 푸터가 목록을 가리지 않습니다.'
        body = '관찰 결과\n' + claim
        folder = Path(self.fixture.tmp.name)
        response, claims, judgment = (folder / name for name in ('answer.md', 'claims.json', 'review.json'))
        response.write_text(body, encoding='utf-8')
        claims.write_text(json.dumps([claim], ensure_ascii=False), encoding='utf-8')
        candidate = self.assessment_cli('prepare-response', '--response-file', response,
            '--claims-file', claims, '--source', self.observation)
        self.assertNotIn('text', candidate['response_binding'])
        self.assertNotIn('claim', candidate['bindings'][0])
        self.assertEqual(self.stored_candidate(candidate)['bindings'][0]['claim'], claim)

        review = self.response_review(candidate)
        review['response']['rationale'] = '전체 답변이 원본과 일치합니다.'
        judgment.write_text(json.dumps(review, ensure_ascii=False), encoding='utf-8')
        recorded = self.assessment_cli('record-response', '--candidate', candidate['candidate_reference'],
            '--judgment-file', judgment)
        self.assertEqual(recorded['status'], 'reviewed')
        self.assertNotIn('response_text', recorded)
        stored = completion_assessment.lookup_current_response(self.source, body)
        self.assertEqual(stored['judgment'], review['response'])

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
        body = 'The captured result shows the footer clear of the list.'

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

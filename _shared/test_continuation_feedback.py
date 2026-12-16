"""The response model's declared remaining work uses existing originals that Core records and binds.

Dependencies: Python 3.11+ standard library and the canonical Core test fixture.
"""
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import completion_assessment as assessment
import test_response_route as fixtures

ledger = fixtures.ledger


class ContinuationFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ResponseRouteTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.event = self.fixture.setup_owned()
        self.fixture.record()
        self.source = dict(GHOST_ALICE_SESSION_INTENT_ROOT=str(self.fixture.root),
                           GHOST_ALICE_PLATFORM='codex', GHOST_ALICE_SESSION_ID='current',
                           CODEX_THREAD_ID='current')
        self.original = Path(self.fixture.tmp.name) / 'original.txt'
        self.original.write_text('The unprocessed required result needs this original passage.')
        body = 'The unprocessed required result needs this original passage.'
        candidate = assessment.prepare_response_review(self.source, response_text=body,
            source_paths=[str(self.original)], claim_statements=[body])
        self.selector = dict(candidate_reference=candidate['candidate_reference'], source_id=candidate['sources'][0]['source_id'])
        self.ref = dict(work_unit_id='first', contract_revision=1, criterion_id='AC1')

    def candidate(self, rows=None, control='active'):
        candidate = self.fixture.candidate()
        candidate['declared_remaining_work'] = dict(schema_version='declared-remaining-work.v1',
            control=control, items=[] if rows is None else rows)
        return candidate

    def required(self):
        return dict(criterion_refs=[self.ref], reason='The required result still needs the original evidence.',
            next_information='Read the selected original passage and resolve its uncertainty.',
            source_refs=[self.selector], prerequisite='ready')

    def read(self):
        return self.fixture.api.read_response_route(**self.fixture.coords)

    def check_item(self, route, index):
        return self.fixture.api.check_remaining_work_item(**self.fixture.coords,
            expected_input_event_id=route['input_event_id'],
            registration_sequence=route['registration_sequence'], item_index=index)

    def test_delayed_declaration_cannot_restore_or_clear_work_without_a_fresh_decision(self):
        f = self.fixture
        pending = self.candidate([self.required()])
        empty = self.candidate()
        for old, new in ((pending, empty), (empty, pending)):
            with self.subTest(previously_pending=bool(old['declared_remaining_work']['items'])):
                f.record(old)
                revision = f.revision()
                f.record(new)
                before = ledger.read_session_state(**f.coords)
                events = ledger.read_session_events(**f.coords)
                request = dict(**f.coords, expected_input_event_id=f.event, candidate=old, boundary_ref='boundary-1')
                with self.assertRaisesRegex(f.api.RouteBindingError, 'expected-revision'):
                    ledger.record_response_route(**request)
                with self.assertRaisesRegex(f.api.RouteBindingError, 'stale ledger revision'):
                    ledger.record_response_route(**request, expected_revision=revision)
                self.assertEqual(ledger.read_session_state(**f.coords), before)
                self.assertEqual(ledger.read_session_events(**f.coords), events)
                self.assertEqual(self.read()['declared_remaining_work'], before['response_route']['declared_remaining_work'])
                # The same contents can be a deliberate new decision.
                current = ledger.record_response_route(**request, expected_revision=before['ledger_revision'])
                self.assertEqual(len(current['declared_remaining_work']['items']), len(old['declared_remaining_work']['items']))

    def test_switching_work_before_the_check_result_replaces_the_selection_only(self):
        from stop_notice import build_stop_notice

        f = self.fixture
        first = f.record(self.candidate([self.required()]))
        second = f.candidate(units=('second',))
        pending = f.record(dict(second, declared_remaining_work={'decision': 'undecided'}))
        event = dict(session_id='current', last_assistant_message='Checking the second unit.')
        notice = build_stop_notice('codex', event, self.source)
        self.assertEqual(notice['registration_sequence'], pending['registration_sequence'])
        self.assertEqual(notice['remaining_work'], {'declared': False})
        history = f.api.read_response_route_at(**f.coords, registration_sequence=first['registration_sequence'])
        self.assertEqual(history['declared_remaining_work'], first['declared_remaining_work'])

        f.record(second, expected_revision=pending['ledger_revision'])
        notice = build_stop_notice('codex', event, self.source)
        self.assertEqual(notice['remaining_work'], {'declared': True, 'control': 'active', 'items': []})

    def test_omitting_a_decision_cannot_clear_held_work_or_reuse_an_empty_list(self):
        self.fixture.record(self.candidate([self.required()]))
        self.original.write_text('The original changed after registration.')
        for held in (True, False):
            before = self.read()
            if held:
                self.assertEqual(self.check_item(before, 0)['source_issue'], 'source-changed')
            else:
                self.assertEqual(before['declared_remaining_work']['items'], [])
            events = ledger.read_session_events(**self.fixture.coords)
            original = self.original.read_bytes()
            for unit in ('first', 'second'):
                candidate = self.fixture.candidate(units=(unit,))
                del candidate['declared_remaining_work']
                with self.subTest(held=held, unit=unit), self.assertRaisesRegex(
                        self.fixture.api.RouteSchemaError, 'declared_remaining_work'):
                    self.fixture.record(candidate)
                self.assertEqual(self.read(), before)
                self.assertEqual(ledger.read_session_events(**self.fixture.coords), events)
                self.assertEqual(self.original.read_bytes(), original)
            if held:
                self.fixture.record(self.candidate())

    def test_invalid_or_missing_items_cannot_mean_an_empty_decision(self):
        self.fixture.record(self.candidate([self.required()]))
        before = self.read()
        incomplete = dict(schema_version='declared-remaining-work.v1', control='active')
        for value in (None, {}, incomplete, dict(incomplete, items=None), dict(incomplete, items=False)):
            candidate = self.fixture.candidate()
            candidate['declared_remaining_work'] = value
            with self.subTest(value=value), self.assertRaises(self.fixture.api.RouteSchemaError):
                self.fixture.record(candidate)
            self.assertEqual(self.read(), before)

    def test_legacy_declaration_alone_supplies_the_decision(self):
        candidate = self.fixture.candidate()
        del candidate['declared_remaining_work']
        candidate['continuation_feedback'] = dict(schema_version='continuation-feedback.v1',
            control='active', required_unprocessed=[self.required()])
        recorded = self.fixture.record(candidate)
        self.assertNotIn('continuation_feedback', recorded)
        self.assertEqual(len(recorded['declared_remaining_work']['items']), 1)

    def test_legacy_mixed_declarations_write_once_and_conflicts_roll_back(self):
        current = self.candidate([self.required()], control='model-reported-human-stop')
        legacy = deepcopy(current['declared_remaining_work'])
        legacy.update(schema_version='continuation-feedback.v1', control='human-stop')
        legacy['required_unprocessed'] = legacy.pop('items')
        candidate = deepcopy(current)
        candidate['continuation_feedback'] = legacy
        recorded = self.fixture.record(candidate)
        self.assertNotIn('continuation_feedback', recorded)
        self.assertEqual(recorded['declared_remaining_work']['control'], 'model-reported-human-stop')
        self.assertEqual(len(recorded['declared_remaining_work']['items']), 1)
        # A mixed legacy control/new container follows the same original-source authentication.
        candidate.pop('continuation_feedback')
        candidate['declared_remaining_work'] = legacy
        again = self.fixture.record(candidate)
        self.assertGreater(again.pop("registration_sequence"), recorded.pop("registration_sequence"))
        self.assertGreater(again.pop("ledger_revision"), recorded.pop("ledger_revision"))
        self.assertEqual(again, recorded)
        before = ledger.read_session_state(**self.fixture.coords)
        events = ledger.read_session_events(**self.fixture.coords)
        conflicting_container = deepcopy(current)
        conflicting_container['continuation_feedback'] = dict(legacy, control='active')
        conflicting_items = deepcopy(candidate)
        conflicting_items['declared_remaining_work']['items'] = []
        conflicting_types = deepcopy(current)
        conflicting_types['continuation_feedback'] = deepcopy(legacy)
        conflicting_types['continuation_feedback']['required_unprocessed'][0]['criterion_refs'][0]['contract_revision'] = True
        conflicting_item_types = deepcopy(current)
        conflicting_item_types['declared_remaining_work']['required_unprocessed'] = deepcopy(legacy['required_unprocessed'])
        conflicting_item_types['declared_remaining_work']['required_unprocessed'][0]['criterion_refs'][0]['contract_revision'] = True
        for invalid in (conflicting_container, conflicting_items, conflicting_types, conflicting_item_types):
            with self.subTest(candidate=invalid), self.assertRaises(self.fixture.api.RouteSchemaError):
                self.fixture.record(invalid)
            self.assertEqual(ledger.read_session_state(**self.fixture.coords), before)
            self.assertEqual(ledger.read_session_events(**self.fixture.coords), events)

    def test_imported_declaration_without_registration_remains_readable(self):
        first, second = self.required(), self.required()
        second['criterion_refs'] = [dict(self.ref, work_unit_id='second')]
        second['source_refs'] = []
        candidate = self.fixture.candidate(units=('first', 'second'))
        candidate['declared_remaining_work'] = self.candidate([first, second])['declared_remaining_work']
        self.fixture.record(candidate)
        state = ledger.read_session_state(**self.fixture.coords)
        legacy = state['response_route'].pop('declared_remaining_work')
        legacy['schema_version'] = 'continuation-feedback.v1'
        legacy['required_unprocessed'] = legacy.pop('items')
        state['response_route'].update(schema_version='response-route.v1', continuation_feedback=legacy)
        # Exercise an imported route whose original JSON has no local registration pointer.
        state['response_route'].pop('registration_sequence')
        with ledger.storage_transaction(self.fixture.root) as connection:
            ledger._save_state(connection, state)
        self.original.write_text('Only the first original changed.')
        route = self.read()
        self.assertEqual(route['continuation_feedback'], legacy)
        self.assertNotIn('declared_remaining_work_issues', route)
        self.assertIsNone(route['registration_sequence'])
        with self.assertRaises(self.fixture.api.RouteBindingError):
            self.check_item(route, 0)
        self.assertEqual(ledger.read_session_state(**self.fixture.coords)['response_route'], state['response_route'])

    def test_current_needed_work_resolves_existing_original_without_another_body_copy(self):
        self.fixture.record(self.candidate([self.required()]))
        route = self.read()
        ref = route['declared_remaining_work']['items'][0]['source_refs'][0]
        self.assertEqual(ref['candidate_reference'], self.selector['candidate_reference'])
        self.assertEqual(ref['source']['locator'], str(self.original))
        self.assertNotIn('text', ref['source'])
        self.assertNotIn('bytes_base64', ref['source'])
        self.assertEqual(route['input_event_id'], self.fixture.event)
        self.assertEqual(route['boundary_ref'], 'boundary-1')

    def test_source_free_declared_item_uses_current_recorded_input_and_selected_criterion(self):
        row = self.required(); row['source_refs'] = []
        self.fixture.record(self.candidate([row]))
        self.assertEqual(self.read()['declared_remaining_work']['items'], [row])

    def test_missing_prerequisite_and_model_reported_human_stop_preserve_the_current_declared_judgment(self):
        row = self.required(); row['prerequisite'] = 'missing'
        self.fixture.record(self.candidate([row], control='model-reported-human-stop'))
        feedback = self.read()['declared_remaining_work']
        self.assertEqual(feedback['control'], 'model-reported-human-stop')
        self.assertEqual(feedback['items'][0]['prerequisite'], 'missing')

    def test_unselected_overlapping_and_unknown_rows_roll_back_the_work_record(self):
        invalid = []
        extra = self.required(); extra['criterion_refs'] = [dict(self.ref, work_unit_id='second')]; invalid.append([extra])
        invalid.append([self.required(), self.required()])
        bad = self.required(); bad['prerequisite']='assume-ready'; invalid.append([bad])
        bad = self.required(); bad['reason']=' '; invalid.append([bad])
        bad = self.required(); bad['source_refs']=[dict(self.selector, source={'locator':'/unverified'})]; invalid.append([bad])
        before = ledger.read_session_state(**self.fixture.coords)
        for rows in invalid:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.fixture.record(self.candidate(rows))
            self.assertEqual(ledger.read_session_state(**self.fixture.coords), before)

    def test_fabricated_source_and_changed_original_are_rejected_atomically(self):
        before = ledger.read_session_state(**self.fixture.coords)
        row = self.required(); row['source_refs']=[dict(self.selector, candidate_reference='sha256:'+'0'*64)]
        with self.assertRaises(ValueError): self.fixture.record(self.candidate([row]))
        self.assertEqual(ledger.read_session_state(**self.fixture.coords), before)
        self.original.write_text('Relevant original changed.')
        with self.assertRaises(ValueError): self.fixture.record(self.candidate([self.required()]))
        self.assertEqual(ledger.read_session_state(**self.fixture.coords), before)

    def test_stop_reports_the_declaration_and_resumption_checks_its_original(self):
        self.fixture.record(self.candidate([self.required()]))
        before = ledger.read_session_state(**self.fixture.coords)
        self.original.write_text('Changed original after its feedback declaration.')
        from native_completion import assess_native_completion
        recorded = assess_native_completion(self.source, text='The work is pending.')['response_route']
        self.assertEqual(recorded['declared_remaining_work'], before['response_route']['declared_remaining_work'])
        self.assertNotIn('declared_remaining_work_issues', recorded)
        route = self.read()
        self.assertEqual(route['status'], 'ready')
        self.assertEqual(route['selected_work_unit_ids'], ['first'])
        self.assertEqual(route['declared_remaining_work'], before['response_route']['declared_remaining_work'])
        self.assertNotIn('declared_remaining_work_issues', route)
        self.assertEqual(self.check_item(route, 0)['source_issue'], 'source-changed')
        self.assertEqual(ledger.read_session_state(**self.fixture.coords), before)

    def test_only_the_selected_item_reads_its_sources_and_only_in_its_registration(self):
        first = self.required()
        second = self.required()
        second['criterion_refs'] = [dict(self.ref, work_unit_id='second')]
        second['source_refs'] = []
        candidate = self.fixture.candidate(units=('first', 'second'))
        candidate['declared_remaining_work'] = self.candidate([first, second])['declared_remaining_work']
        self.fixture.record(candidate)
        before = ledger.read_session_state(**self.fixture.coords)
        self.original.write_text('First group original changed; second group is independent.')
        with patch('source_reference.verify_source', side_effect=AssertionError('unselected source opened')):
            route = self.read()
            self.assertIsNone(self.check_item(route, 1)['source_issue'])
        self.assertEqual(self.check_item(route, 0)['source_issue'], 'source-changed')
        projected = {k:v for k,v in route.items() if k != 'current_input_event_id'}
        self.assertEqual(ledger.json_digest(projected), ledger.json_digest(before['response_route']))
        self.assertEqual(ledger.read_session_state(**self.fixture.coords), before)
        self.fixture.record(self.candidate([dict(self.required(), source_refs=[])]))
        with self.assertRaises(self.fixture.api.RouteBindingError):
            self.check_item(route, 0)

    def test_structured_controls_are_rejected_as_schema_errors_without_mutation(self):
        before = ledger.read_session_state(**self.fixture.coords)
        for value in ({'control': 'active'}, ['ready']):
            with self.subTest(field='control', value=value), self.assertRaises(self.fixture.api.RouteSchemaError):
                self.fixture.record(self.candidate([self.required()], control=value))
            row = self.required(); row['prerequisite'] = value
            with self.subTest(field='prerequisite', value=value), self.assertRaises(self.fixture.api.RouteSchemaError):
                self.fixture.record(self.candidate([row]))
            self.assertEqual(ledger.read_session_state(**self.fixture.coords), before)

    def test_latest_input_keeps_previous_feedback_current_without_rebinding_its_original_input(self):
        self.fixture.record(self.candidate([self.required()]))
        latest = self.fixture.intake('Stop the previous work.')
        route = self.read()
        self.assertNotEqual(latest, self.fixture.event)
        self.assertEqual(route['status'], 'ready')
        self.assertEqual(route['input_event_id'], self.fixture.event)
        self.assertEqual(route['current_input_event_id'], self.fixture.event)

    def test_direct_canonical_writer_authenticates_sources_and_matches_original_event_digest(self):
        route = ledger.record_response_route(**self.fixture.coords,
            expected_revision=self.fixture.revision(),
            expected_input_event_id=self.fixture.event, candidate=self.candidate([self.required()]),
            boundary_ref='test-boundary')
        self.assertIn('source', route['declared_remaining_work']['items'][0]['source_refs'][0])
        state = ledger.read_session_state(**self.fixture.coords)
        projected = {k:v for k,v in self.read().items() if k!='current_input_event_id'}
        self.assertEqual(ledger.json_digest(projected), ledger.json_digest(state['response_route']))
        self.assertNotIn(self.original.read_text(), json.dumps(state['response_route']))


if __name__ == '__main__':
    unittest.main()

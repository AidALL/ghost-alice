"""Claude native intake origin: input recording and transcript row ownership.

Dependencies: Python standard library. Every ledger and transcript lives in a
temporary directory; no test reads or writes an installed ledger.
"""
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import uuid
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'session-intent-analyzer' / 'scripts'))
import session_intent_ledger as ledger
import test_native_transcript as shapes
import claude_context_adapter as adapter
import native_transcript as native
from test_claude_context_adapter import id_line_row, prefix_boundary

SESSION = shapes.SESSION


def digest(text):
    return 'sha256:' + hashlib.sha256(text.encode()).hexdigest()


class IntakeOriginQueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'intent'
        self.log = Path(tmp.name) / 'projects' / 'native' / (SESSION + '.jsonl')
        self.log.parent.mkdir(parents=True)
        self.log.write_text('')
        self.coords = dict(root=self.root, platform='claude', session_id=SESSION)

    def stage(self, text, row=None, *, prompt_id=None, boundary=None):
        observation = ledger.build_input_observation(platform='claude', session_id=SESSION, raw_input=text)
        if boundary is None:
            boundary = native.capture_append_boundary(str(self.log))
        ledger.stage_native_input(**self.coords, raw_input=text, prompt_id=prompt_id or (row or {}).get('promptId'),
                                  observation=observation, transcript_boundary=boundary)
        event_id = observation['input_event_id']
        if row is not None:
            self.deliver(event_id, row)
        return event_id

    def legacy(self, text, prompt_id='typed'):
        """Write the old on-disk delivery without an input ID or a recorded input."""
        entry = dict(platform='claude', session_id=SESSION, native_prompt_id=prompt_id, observed_at=ledger.utc_now(),
                     input_digest=digest(text), input_char_count=len(text), transport_observation_id=uuid.uuid4().hex,
                     transcript_boundary=prefix_boundary(self.log.resolve(), self.log.read_bytes(), self.log.stat().st_size))
        with ledger.storage_transaction(self.root) as connection:
            state = ledger._load_state_for_update(connection, ledger.session_paths(**self.coords), 'claude', SESSION)
            state['pending_native_inputs'].append(entry)
            ledger._write_state_and_event(connection, state, dict(event='native-input-staged', ts=entry['observed_at'],
                recording_path='hook', **{k: entry[k] for k in ('platform', 'session_id', 'transport_observation_id',
                                                               'input_digest', 'input_char_count')}))
        return entry['transport_observation_id']

    def deliver(self, event_id, row):
        key = row.get('uuid', 'user-' + event_id)
        self.append(dict(row, uuid=key))
        self.append(id_line_row(event_id, uuid='hook-' + key, parent=key))

    def append(self, row):
        with self.log.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row) + '\n')

    def reconcile(self):
        return ledger.reconcile_native_inputs(**self.coords)

    def events(self, name=None):
        return [event for event in ledger.read_session_events(**self.coords) if name is None or event['event'] == name]

    def texts(self):
        with ledger._read_connection(self.root) as connection:
            return connection.execute('SELECT input_event_id,input_text FROM core_input_texts ORDER BY event_sequence').fetchall()

    def human(self, text):
        event_id = self.stage(text, shapes.typed_human(text))
        state = self.reconcile()
        self.assertEqual(state['latest_input_event_id'], event_id)
        self.assertEqual(state['latest_input_digest'], digest(text))
        self.assertFalse(state['pending_native_inputs'])
        return state

    def test_invalid_queue_entry_rolls_back_the_input_and_leaves_the_previous_queue_readable(self):
        current = self.stage('first')
        before = self.events()
        observation = ledger.build_input_observation(platform='claude', session_id=SESSION, raw_input='second')
        boundary = native.capture_append_boundary(str(self.log))
        for invalid in (dict(observation=dict(observation, input_event_id='bad')),
                        dict(transport_observation_id='bad'), dict(transcript_boundary='bad')):
            with self.subTest(field=next(iter(invalid))):
                args = dict(observation=observation, transcript_boundary=boundary)
                with self.assertRaises(ValueError):
                    ledger.stage_native_input(**self.coords, raw_input='second', prompt_id=None, **(args | invalid))
        self.assertEqual(self.events(), before)
        self.assertEqual(self.texts(), [(current, 'first')])
        self.assertEqual(self.reconcile()['latest_input_event_id'], current)

    def test_hook_records_the_input_before_the_row_and_reconciliation_never_records_it_again(self):
        text = 'A private message with trailing spaces.  '
        event_id = self.stage(text)
        state = self.reconcile()
        entry, = state['pending_native_inputs']
        self.assertEqual(state['latest_input_event_id'], event_id)
        self.assertEqual(entry['input_event_id'], event_id)
        self.assertEqual(self.texts(), [(event_id, text)])
        self.assertNotIn(text, json.dumps([entry, self.events()]))
        self.assertEqual([e['input_event_id'] for e in self.events()], [event_id, event_id])
        self.deliver(event_id, dict(shapes.typed_human(text), promptId='different'))
        self.assertFalse(self.reconcile()['pending_native_inputs'])
        self.reconcile()
        self.assertEqual([e['event'] for e in self.events()],
                         ['input-observed', 'native-input-staged', 'native-input-resolved'])
        self.assertEqual(self.texts(), [(event_id, text)])

    def test_equal_text_and_reverse_arrival_keep_each_input_on_its_own_row(self):
        first = self.stage('Same')
        second = self.stage('Same')
        self.assertNotEqual(first, second)
        self.deliver(second, dict(shapes.typed_human('Same'), uuid='second'))
        self.deliver(first, dict(shapes.queued_human('Same'), uuid='first'))
        self.assertFalse(self.reconcile()['pending_native_inputs'])
        self.assertEqual([(e['input_event_id'], e['link_key']) for e in self.events('native-input-resolved')],
                         [(first, 'first'), (second, 'second')])
        self.assertEqual(self.texts(), [(first, 'Same'), (second, 'Same')])

    def test_an_unrecorded_prompt_never_supplies_an_equal_input_with_a_row(self):
        event = self.stage('same')
        self.append(dict(shapes.queued_human('same'), uuid='unrecorded'))
        self.assertTrue(self.reconcile()['pending_native_inputs'])
        self.deliver(event, dict(shapes.queued_human('same'), uuid='recorded'))
        self.assertFalse(self.reconcile()['pending_native_inputs'])
        self.assertEqual([e['link_key'] for e in self.events('native-input-resolved')], ['recorded'])

    def test_an_unlocated_input_keeps_its_text_and_never_claims_a_late_row(self):
        first = self.stage('same')
        self.append(dict(shapes.typed_human('broken \ud800 row'), promptId=None))
        second = self.stage('same', dict(shapes.queued_human('same'), uuid='second'))
        self.assertFalse(self.reconcile()['pending_native_inputs'])
        self.deliver(first, dict(shapes.typed_human('same'), uuid='late'))
        self.reconcile()
        self.assertEqual([e['input_event_id'] for e in self.events('native-input-unlocated')], [first])
        self.assertEqual([e['link_key'] for e in self.events('native-input-resolved')], ['second'])
        self.assertEqual(self.texts(), [(first, 'same'), (second, 'same')])

    def test_two_possible_rows_never_bind_the_first_input(self):
        event = self.stage('hello')
        for key in ('one', 'two'):
            self.deliver(event, dict(shapes.typed_human('hello'), uuid=key))
        self.assertTrue(self.reconcile()['pending_native_inputs'])
        self.assertFalse(self.events('native-input-resolved'))
        self.stage('notice', shapes.queued_app_event('notice'))
        self.assertFalse(self.reconcile()['pending_native_inputs'])
        self.assertEqual(self.events('native-input-unlocated')[0]['input_event_id'], event)

    def test_all_senders_get_a_link_key_and_an_input_but_only_sdk_gets_a_frozen_original(self):
        unknown = shapes.queued(dict(type='queued_command', prompt='text', rowSource='local'))
        cases = [('sdk', shapes.desktop_sdk('text')), ('human', shapes.queued_human('text')),
                 ('unknown', unknown), ('context', shapes.queued_app_event('text')),
                 ('notification', shapes.queued_peer('text'))]
        ids = [self.stage('text', dict(row, uuid=actor)) for actor, row in cases]
        state = self.reconcile()
        self.assertFalse(state['pending_native_inputs'])
        self.assertEqual(state['latest_input_event_id'], ids[-1])
        self.assertEqual([(e['actor'], e['link_key'], e['input_event_id']) for e in self.events('native-input-resolved')],
                         [(actor, actor, event) for (actor, _), event in zip(cases, ids)])
        with ledger._read_connection(self.root) as connection:
            self.assertEqual(connection.execute('SELECT input_event_id FROM core_context_intakes').fetchall(), [(ids[0],)])
            self.assertEqual(ledger._context_input_binding(connection, self.root, state, ids[0])['native_input_record'], 1)

    def test_pending_notification_cannot_block_writes_bound_to_the_first_input(self):
        first = self.stage('first', shapes.typed_human('first'))
        second = self.stage('notice')
        ledger.record_turn(**self.coords, expected_input_event_id=first, intent_delta={'current_goal': 'Answer first'})
        state = self.reconcile()
        self.assertEqual((state['latest_input_event_id'], state['answered_input_event_id']), (second, first))
        self.assertEqual(state['pending_native_inputs'][0]['input_event_id'], second)
        self.assertEqual(state['intake_status'], 'observed')

    def test_io_error_preserves_the_head_even_if_a_later_input_is_visible(self):
        head = self.stage('missing')
        self.stage('later', shapes.typed_human('later'))
        before = self.events()
        with mock.patch.object(adapter.TranscriptSnapshot, 'read', side_effect=PermissionError), \
             mock.patch.object(ledger, '_later_located') as probe:
            state = self.reconcile()
            probe.assert_not_called()
        self.assertEqual(self.events(), before)
        self.assertEqual(state['pending_native_inputs'][0]['input_event_id'], head)
        self.assertFalse(self.reconcile()['pending_native_inputs'])

    def test_scan_starts_at_the_previous_boundary_when_the_row_predates_its_hook(self):
        self.log.write_bytes(b'{}\n' * 2000)
        self.stage('one', shapes.typed_human('one'))
        start = self.log.stat().st_size
        self.append(dict(shapes.queued_human('two'), uuid='second'))
        second = self.stage('two')
        self.append(id_line_row(second, uuid='hook', parent='second'))
        state = self.reconcile()
        self.assertFalse(state['pending_native_inputs'])
        self.assertEqual(self.events('native-input-resolved')[-1]['native_row']['start_offset'], start)
        self.assertGreater(state['native_input_last_boundary']['offset'], start)

    def test_scan_chooses_the_earlier_offset_only_for_the_same_path(self):
        previous = dict(path='a', offset=20)
        state = dict(native_input_last_boundary=previous)
        for candidate in (None, dict(path='a', offset=20), dict(path='a', offset=22)):
            self.assertIs(ledger._scan_boundary(state, candidate), previous)
        for candidate in (dict(path='a', offset=19), dict(path='b', offset=22)):
            self.assertIs(ledger._scan_boundary(state, candidate), candidate)

    def test_legacy_stage_requires_a_unique_prompt_id_and_text(self):
        self.legacy('old')
        self.append(shapes.queued_human('old'))
        self.append(dict(shapes.typed_human('old'), promptId='other'))
        self.assertTrue(self.reconcile()['pending_native_inputs'])
        self.append(dict(shapes.typed_human('old'), uuid='original'))
        state = self.reconcile()
        self.assertFalse(state['pending_native_inputs'])
        event, = self.events('staged-input-recorded')
        self.assertEqual(state['latest_input_event_id'], event['event_id'])
        self.assertEqual(self.texts(), [(event['event_id'], 'old')])
        self.assertFalse(self.events('input-observed'))

    def test_legacy_queue_cannot_replace_a_new_input_and_a_missing_legacy_row_gets_no_text(self):
        self.legacy('absent')
        self.legacy('old')
        self.append(shapes.typed_human('old'))
        current = self.stage('new', shapes.typed_human('new'))
        self.assertEqual(self.reconcile()['latest_input_event_id'], current)
        missing, old = self.events('staged-input-recorded')
        self.assertEqual(self.events('native-input-unlocated')[0]['input_event_id'], missing['event_id'])
        self.assertEqual(self.texts(), [(current, 'new'), (old['event_id'], 'old')])
        self.assertFalse(self.events('staged-input-made-current'))

    def test_an_assigned_row_cannot_be_taken_in_this_or_the_next_call(self):
        boundary = native.capture_append_boundary(str(self.log))
        first = self.stage('same', dict(shapes.typed_human('same'), uuid='original'))
        second = self.stage('same', boundary=boundary)
        self.append(id_line_row(second, uuid='other', parent='original'))
        self.assertTrue(self.reconcile()['pending_native_inputs'])
        self.assertTrue(self.reconcile()['pending_native_inputs'])
        self.assertEqual([e['input_event_id'] for e in self.events('native-input-resolved')], [first])

    def test_a_new_assignment_also_reserves_the_same_uuidless_row_in_a_copied_file(self):
        self.legacy('same')
        self.append(shapes.typed_human('same'))
        original = self.log.read_bytes()
        self.log = self.log.with_name('copy.jsonl')
        self.log.touch()
        later = self.legacy('same')
        self.log.write_bytes(original)
        for _ in range(2):
            pending, = self.reconcile()['pending_native_inputs']
            self.assertEqual(pending['transport_observation_id'], later)
            self.assertEqual(len(self.events('native-input-resolved')), 1)

    def test_a_duplicate_uuid_cannot_redirect_an_id_line_to_an_unrelated_row(self):
        event = self.stage('same')
        row = dict(shapes.typed_human('same'), uuid='duplicate')
        self.deliver(event, row)
        self.append(row)
        self.assertTrue(self.reconcile()['pending_native_inputs'])
        self.assertFalse(self.events('native-input-resolved'))

    def test_a_broken_id_chain_cannot_free_its_prompt_for_a_legacy_delivery(self):
        for duplicate in ('hook', 'middle', 'prompt', None):
            with self.subTest(duplicate=duplicate):
                self.root = self.root.parent / str(duplicate)
                self.coords['root'] = self.root
                self.log.write_bytes(b'')
                self.legacy('same')
                event = self.stage('same')
                self.append(dict(shapes.typed_human('same'), uuid='prompt'))
                self.append(dict(type='system', sessionId=SESSION, uuid='middle', parentUuid='prompt'))
                self.append(id_line_row(event, uuid='hook', parent='middle'))
                if duplicate:
                    self.append(dict(type='system', sessionId=SESSION, uuid=duplicate, parentUuid='unrelated'))
                state = self.reconcile()
                self.assertEqual(len(state['pending_native_inputs']), 2 if duplicate else 0)
                self.assertEqual([e['input_event_id'] for e in self.events('native-input-resolved')],
                                 [] if duplicate else [event])
                self.assertEqual(self.texts(), [(event, 'same')])

    def test_legacy_assignment_under_an_old_file_key_reserves_only_a_matching_row(self):
        self.log.write_bytes(b'{}\n' * 2000)
        prefix = self.log.read_bytes()
        for kind in ('native-input-resolved', 'native-input-superseded'):
            with self.subTest(kind=kind):
                self.root = self.root.parent / kind
                self.coords['root'] = self.root
                self.log.write_bytes(prefix)
                transport = self.legacy('old')
                self.append(shapes.typed_human('old'))
                row = dict(cursor_key=digest('former device'), start_offset=len(prefix), end_offset=self.log.stat().st_size)
                with ledger.storage_transaction(self.root) as connection:
                    state = ledger._load_state_for_update(connection, ledger.session_paths(**self.coords), 'claude', SESSION)
                    state['pending_native_inputs'] = []
                    ledger._write_state_and_event(connection, state, dict(event=kind, ts=ledger.utc_now(), platform='claude',
                        session_id=SESSION, transport_observation_id=transport, native_row=row, actor='unknown'))
                self.log.write_bytes(prefix)
                self.legacy('old')
                self.append(shapes.typed_human('old'))
                self.assertTrue(self.reconcile()['pending_native_inputs'])
                self.log.write_bytes(prefix)
                self.legacy('new')
                self.append(shapes.typed_human('new'))
                self.assertFalse(self.reconcile()['pending_native_inputs'])
                self.assertEqual([text for _, text in self.texts()], ['new'])
                self.assertEqual(self.events('native-input-resolved')[-1]['native_row']['start_offset'], len(prefix))

    def test_legacy_same_prompt_id_and_same_text_on_two_rows_is_ambiguous(self):
        self.legacy('same')
        for key in ('first', 'second'):
            self.append(dict(shapes.typed_human('same'), uuid=key))
        self.assertTrue(self.reconcile()['pending_native_inputs'])
        self.assertFalse(self.events('native-input-resolved'))
        self.assertFalse(self.texts())

    def test_recheck_of_a_moved_row_uses_absolute_offsets_and_session_and_content(self):
        raw = json.dumps(dict(shapes.typed_human('a'), uuid='old')).encode() + b'\n'
        row = dict(start_offset=10, end_offset=10 + len(raw), cursor_key='other-device')
        match = ledger._native_row_match
        self.assertEqual(match(adapter, raw, row, SESSION, digest('a'), 1, base=10), ('old', 'a'))
        for invalid in (dict(row, start_offset=True), dict(row, start_offset=9), dict(row, end_offset=11 + len(raw))):
            self.assertIsNone(match(adapter, raw, invalid, SESSION, digest('a'), 1, base=10))
        self.assertIsNone(match(adapter, raw, row, 'other', digest('a'), 1, base=10))
        self.assertIsNone(match(adapter, raw, row, SESSION, digest('b'), 1, base=10))

    def test_failed_reconcile_is_recorded_once_per_session_with_a_count(self):
        self.human('Typed request.')
        for error in (sqlite3.OperationalError('database is locked'),
                      UnicodeEncodeError('utf-8', 'x\ud800', 1, 2, 'surrogates not allowed')):
            ledger.record_native_intake_failure(**self.coords, error=error)
        state = ledger.read_session_state(**self.coords)
        failure = state['native_intake_failure']
        self.assertEqual((failure['count'], failure['error']), (2, 'UnicodeEncodeError'))
        self.assertLessEqual(failure['first_at'], failure['last_at'])
        self.assertTrue(failure['detail'].isascii())
        self.assertEqual([event['error'] for event in self.events('native-intake-failed')],
                         ['OperationalError', 'UnicodeEncodeError'])
        self.assertEqual(state['latest_input_digest'], digest('Typed request.'))
        listed = ledger.list_native_intake_failures(self.root, 'claude')
        self.assertEqual([(item['session_id'], item['count'], item['error']) for item in listed],
                         [(SESSION, 2, 'UnicodeEncodeError')])
        self.assertEqual(ledger.list_native_intake_failures(self.root, 'codex'), [])

    def test_repeated_failures_of_one_kind_count_without_new_events(self):
        """A cause that persists fails every PreToolUse and Stop; the count carries that, an event per repeat would not."""
        self.human('Typed request.')
        errors = [ValueError('native transcript cursors are invalid')] * 3 + [
            KeyError('pending'), KeyError('cursor'), ValueError('native transcript cursors are invalid')]
        for error in errors:
            ledger.record_native_intake_failure(**self.coords, error=error)
        state = ledger.read_session_state(**self.coords)
        failure = state['native_intake_failure']
        self.assertEqual((failure['count'], failure['error'], failure['detail']),
                         (len(errors), 'ValueError', 'native transcript cursors are invalid'))
        self.assertLessEqual(failure['first_at'], failure['last_at'])
        self.assertEqual([event['error'] for event in self.events('native-intake-failed')],
                         ['ValueError', 'KeyError', 'ValueError'])
        # A state-only save keeps the revision paired with the last event.
        self.assertEqual(state['ledger_revision'], self.events()[-1]['ledger_revision'])
        self.assertEqual([(item['count'], item['error']) for item in ledger.list_native_intake_failures(self.root)],
                         [(len(errors), 'ValueError')])

    def test_an_input_staged_before_the_transcript_file_exists_still_binds(self):
        self.log.unlink()
        self.human('First message of a session whose transcript file does not exist yet.')

    def test_queued_app_event_keeps_the_human_route(self):
        event = self.human('Push the branch and open the pull request.')['latest_input_event_id']
        ledger.record_turn(**self.coords, expected_input_event_id=event, intent_delta={'acceptance_criteria': [
            dict(id='AC1', summary='The pull request is open', source='user-said', selectable=True,
                 work_unit_id='publish', contract_revision=1)]})
        candidate = {
            'schema_version': 'response-route.v1',
            'declared_remaining_work': dict(schema_version='declared-remaining-work.v1', control='active', items=[]),
            'routing_surface': {'response_mode': 'normal', 'boundary_contract': 'required',
                                'reason': 'authorized publication'},
            'work_units': [dict(work_unit_id='publish', contract_revision=1, kind='execution', selectable=True,
                                owner={'platform': 'claude', 'session_id': SESSION})],
            'selected_work_unit_ids': ['publish'],
            'selected_criteria': [dict(work_unit_id='publish', contract_revision=1, criterion_id='AC1')],
        }
        ledger.record_response_route(**self.coords, expected_input_event_id=event, candidate=candidate,
                                     boundary_ref='boundary-1')
        event_text = '<ci-monitor-event>Auto-fix enabled.</ci-monitor-event>'
        self.stage(event_text, shapes.queued_app_event(event_text))
        state = self.reconcile()
        self.assertEqual(state['response_route']['status'], 'ready')
        self.assertEqual(ledger.read_response_route(**self.coords)['status'], 'ready')
        ledger.record_response_route(**self.coords, expected_input_event_id=event, candidate=candidate,
                                     expected_revision=state['ledger_revision'], boundary_ref='boundary-1')

    def test_a_new_input_is_recorded_where_the_number_of_copied_events_is_unknown(self):
        copied = dict(event='input-observed', platform='claude', session_id=SESSION, event_id='copied',
                      input_event_id='copied', input_digest=digest('Copied request.'), input_char_count=15)
        paths = ledger.session_paths(**self.coords)
        ledger.write_json(paths['state'], dict(ledger.default_state('claude', SESSION), latest_input_event_id='copied',
                                               latest_input_digest=copied['input_digest'], latest_input_char_count=15))
        paths['events'].write_text(json.dumps(copied) + '\n', encoding='utf-8')
        ledger.migrate_session(**self.coords)
        with ledger.storage_transaction(self.root) as connection:
            # An earlier release copied the files without recording how many events they held.
            self.assertEqual(connection.execute('DELETE FROM legacy_import_counts').rowcount, 1)
        state = self.human('Typed after the copy.')
        with ledger._read_connection(self.root) as connection:
            recorded = ledger._recorded_input(connection, state, state['latest_input_event_id'])
            self.assertIsNone(ledger._recorded_input(connection, state, 'copied'))
        self.assertEqual(recorded[1:3], (digest('Typed after the copy.'), len('Typed after the copy.')))

    def test_reconcile_reads_each_transcript_once(self):
        for index in range(30):
            text = f'Typed request {index}.'
            self.stage(text, dict(shapes.typed_human(text), promptId=f'prompt-{index}'))
        opened = []
        original = Path.open
        def counting_open(path, *args, **kwargs):
            if Path(path).resolve() == self.log.resolve():
                opened.append(args[0] if args else kwargs.get('mode', 'r'))
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, 'open', counting_open):
            state = self.reconcile()
        self.assertEqual(state['pending_native_inputs'], [])
        self.assertEqual(len(self.events('input-observed')), 30)
        self.assertEqual(len(opened), 1)


if __name__ == '__main__':
    unittest.main()

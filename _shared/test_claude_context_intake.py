"""Authenticate SDK originals while preserving the input selected for the response."""
import copy
from contextlib import closing
import io
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_response_route as fixtures
import claude_context_adapter as adapter
import context_lifecycle as lifecycle
import completion_assessment as completion
import response_context_use as uses
import source_lookup
import source_reference

core = fixtures.ledger


def stage_input(coords, log, text, prompt_id=None):
    observation = core.build_input_observation(platform='claude', session_id=coords['session_id'], raw_input=text)
    boundary = core._shared_module('native_transcript').capture_append_boundary(str(log))
    core.stage_native_input(**coords, raw_input=text, prompt_id=prompt_id, observation=observation,
                            transcript_boundary=boundary)
    return observation


def input_id_row(parent, observation):
    """The UserPromptSubmit systemMessage attachment is visible only in the native transcript."""
    return dict(type='attachment', sessionId=parent['sessionId'], isSidechain=False,
                uuid='hook-' + parent['uuid'], parentUuid=parent['uuid'],
                attachment=dict(type='hook_system_message', hookEvent='UserPromptSubmit',
                                content=adapter.input_id_line(observation['input_event_id'])))


class ClaudeContextIntakeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ResponseRouteTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.coords['platform'] = 'claude'
        self.coords = self.fixture.coords
        self.home = Path(self.fixture.tmp.name) / 'claude'
        self.log = self.home / 'projects' / 'native-project' / 'current.jsonl'
        self.log.parent.mkdir(parents=True)
        self.source = dict(GHOST_ALICE_SESSION_INTENT_ROOT=str(self.fixture.root),
            GHOST_ALICE_PLATFORM='claude', GHOST_ALICE_SESSION_ID='current',
            GHOST_ALICE_CLAUDE_DIR=str(self.home))
        self.rows = []
        self.append(self.row('user', 'Earlier context remains retrievable.'))
        self.append(self.row('assistant', [dict(type='thinking', thinking='signed native reasoning', signature='fixture-signature'),
            dict(type='tool_use', id='read-existing', name='Read', input={'file_path':'/fixture/source'})]))
        self.append(self.row('user', [dict(type='tool_result', tool_use_id='read-existing',
            content='consumed navigation ' * 500), dict(type='text', text='Necessary sibling remains.')]))
        self.choice = dict(record=3, block_index=0, kind='output', disposition='replace',
            summary='Navigation served the source decision; uncertainty remains.',
            next_need='Retrieve the original if the source decision changes.')

    def row(self, role, content, **metadata):
        return dict(dict(type=role, sessionId='current', isSidechain=False,
            uuid=f'row-{len(self.rows)+1}', message=dict(role=role, content=copy.deepcopy(content))), **metadata)

    def append(self, row):
        self.rows.append(row)
        with self.log.open('a') as stream:
            stream.write(json.dumps(row) + '\n')

    def request(self):
        return dict(model='fixture', messages=[copy.deepcopy(row['message']) for row in self.rows if 'message' in row])

    def stage(self, text='Continue the source comparison.', *, actor='sdk', metadata=None):
        prompt = f'prompt-{len(self.rows)+1}'
        observation = stage_input(self.coords, self.log, text, prompt)
        values = dict(entrypoint='sdk-cli', userType='external', promptSource='sdk', turnOrigin='sdk')
        if actor == 'human':
            values.update(origin={'kind':'human'}, turnOrigin='human')
        values.update(metadata or {})
        self.append(self.row('user', text, promptId=prompt, **values))
        self.append(input_id_row(self.rows[-1], observation))
        return core.read_session_state(**self.coords)['pending_native_inputs'][-1]

    def reconcile(self):
        lifecycle.prepare_native_request(self.request(), self.fixture.root, self.home,
            platform='claude', session_id='current')
        return core.read_session_state(**self.coords)

    def binding(self, expected=None):
        return lifecycle.context_input_binding(self.source, expected)

    def publish_call(self):
        self.append(self.row('assistant', [dict(type='tool_use', id='publish-context', name='Bash',
            input={'command':'already-required context publication'}, caller={'type':'direct'})]))

    def complete_publication(self, receipt):
        self.append(self.row('user', [dict(type='tool_result', tool_use_id='publish-context',
            content=[dict(type='text', text=json.dumps(receipt))]), dict(type='text', text='Necessary carrier sibling.')]))

    def select(self, request=None):
        return lifecycle.select_request(request or self.request(), self.fixture.root, self.home,
            platform='claude', session_id='current', native_betas=('context-management-2025-06-27',))

    def test_sdk_keeps_the_staged_input_identity_and_one_original_observation(self):
        observed = self.stage()
        event_id = observed['input_event_id']
        self.assertEqual(core.read_session_state(**self.coords)['latest_input_event_id'], event_id)
        state = self.reconcile()
        self.assertFalse(state['pending_native_inputs'])
        self.assertEqual(state['latest_input_event_id'], event_id)
        binding = self.binding()
        self.assertEqual(binding['input_event_id'], event_id)
        self.assertTrue(binding['context_only'])
        self.assertEqual(binding['input_digest'], observed['input_digest'])
        events = core.read_session_events(**self.coords)
        self.assertEqual([e['event'] for e in events], ['input-observed', 'native-input-staged', 'native-input-resolved'])
        self.assertEqual([e['input_event_id'] for e in events], [event_id] * 3)
        self.assertNotIn('context_input_event_id', events[-1])
        self.assertEqual(events[-1]['link_key'], self.rows[3]['uuid'])
        with closing(sqlite3.connect(self.fixture.root / 'ghost-state.sqlite3')) as tx:
            self.assertEqual(tx.execute('SELECT input_event_id FROM canonical_intakes').fetchall(), [(event_id,)])
            raw, staged, resolved = tx.execute(
                'SELECT payload_json, staged_sequence, resolved_sequence FROM core_context_intakes').fetchone()
            self.assertEqual((staged, resolved), (2, 3))
            record = json.loads(raw)
            self.assertEqual(record['observation'], observed)
            self.assertNotIn('native_file_identity', record)
            self.assertNotIn('Continue the source comparison.', raw)
            with self.assertRaises(sqlite3.IntegrityError):
                tx.execute('UPDATE core_context_intakes SET payload_json=?', ('{}',))

    def assert_disposition(self, receipt, event, record):
        with core._read_connection(self.fixture.root) as connection:
            stored = json.loads(connection.execute('SELECT payload_json FROM core_context_dispositions WHERE reference=?',
                (receipt['reference'],)).fetchone()[0])
        self.assertEqual((stored['input_binding']['input_event_id'], stored['native_input_record']), (event, record))

    def test_sdk_publication_cli_and_signed_selection_reach_the_real_content_path(self):
        self.stage(); self.reconcile(); self.publish_call()
        stdout = io.StringIO()
        with patch.dict('os.environ', self.source), redirect_stdout(stdout):
            lifecycle.main(['--root',str(self.fixture.root),'--native-dir',str(self.home),
                '--platform','claude','--session-id','current','--selection-json',json.dumps([self.choice]),
                '--project-replacements'])
        receipt = json.loads(stdout.getvalue())
        self.assertIn('replacement_context', receipt)
        self.assertEqual(self.select().state, 'preserved')
        self.complete_publication(receipt)
        before = self.log.read_bytes(); request = self.request()
        result = self.select(request)
        self.assertEqual((result.state, result.reason), ('selected','server-context-replace-requested'))
        self.assertEqual(result.request['messages'], request['messages'])
        self.assertEqual(result.observations[0]['replacement_carrier']['tool_use_id'], 'publish-context')
        self.assertEqual(self.log.read_bytes(), before)
        changed = copy.deepcopy(request); changed['messages'][3]['content'] += ' changed native sibling'
        self.assertEqual(self.select(changed).state, 'preserved')

    def test_historical_sdk_binding_and_retained_selection_survive_new_sdk_input(self):
        self.stage(); self.reconcile(); first = self.binding(); self.publish_call()
        receipt = lifecycle.record_disposition(self.source, first['input_event_id'], [self.choice], project_replacements=True)
        self.complete_publication(receipt)
        self.stage('Next content decision.'); self.reconcile()
        self.assertNotEqual(self.binding()['input_event_id'], first['input_event_id'])
        self.assertEqual(self.binding(first['input_event_id']), first)
        self.assertEqual(self.select().state, 'selected')
        later = lifecycle.record_disposition(self.source, first['input_event_id'], [self.choice])
        self.assert_disposition(later, first['input_event_id'], 4)

    def setup_human_authority(self):
        self.stage('Human authorized implementation.', actor='human'); state = self.reconcile()
        event = state['latest_input_event_id']
        core.record_turn(**self.coords, expected_input_event_id=event, intent_delta={'acceptance_criteria':[
            self.fixture.criterion('first'),dict(id='ownerless', summary='Original proof', source='user-said', selectable=True)]})
        candidate = self.fixture.candidate(); candidate['work_units'][0]['owner']['platform'] = 'claude'
        core.record_response_route(**self.coords, expected_input_event_id=event, candidate=candidate, boundary_ref='boundary-1')
        return event, candidate, core.read_session_state(**self.coords)

    def test_later_sdk_input_keeps_the_answered_route_until_another_input_is_named(self):
        human, candidate, before = self.setup_human_authority()
        sdk = self.stage()['input_event_id']
        state = self.reconcile()
        self.assertEqual((state['latest_input_event_id'], state['answered_input_event_id']), (sdk, human))
        self.assertEqual(state['acceptance_criteria'], before['acceptance_criteria'])
        self.assertEqual(state['response_route'], before['response_route'])
        self.assertEqual(core.read_response_route(**self.coords)['status'], 'ready')
        self.assertEqual(completion.response_input_binding(self.source, sdk)['input_event_id'], sdk)
        with core._read_connection(self.fixture.root) as tx:
            owner = dict(platform='claude', session_id='current')
            self.assertEqual(completion._current_contract(core, self.fixture.root, owner, tx)[1], human)
        core.record_turn(**self.coords, expected_input_event_id=sdk, intent_delta={'current_goal':'Compare the next source'})
        self.assertEqual(core.read_response_route(**self.coords)['status'], 'stale')
        route = core.record_response_route(**self.coords, expected_input_event_id=sdk, candidate=candidate,
            expected_revision=core.read_session_state(**self.coords)['ledger_revision'], boundary_ref='boundary-1')
        self.assertEqual((route['input_event_id'], route['status']), (sdk, 'ready'))

    def test_later_inputs_keep_the_original_sdk_binding_available(self):
        self.stage()
        self.reconcile()
        first = self.binding()
        for source in ('agent', 'hook'):
            event = core.build_input_observation(platform='claude', session_id='current', raw_input='Later input')
            core.record_turn(**self.coords, raw_input='Later input', recording_path=source, observation=event)
            self.assertEqual(self.binding()['input_event_id'], event['input_event_id'])
            self.assertNotIn('context_only', self.binding())
        later = self.stage('Genuine human transition.', actor='human')
        self.reconcile()
        self.assertEqual(self.binding()['input_event_id'], later['input_event_id'])
        self.assertNotIn('context_only', self.binding())
        self.assertEqual(self.binding(first['input_event_id']), first)

    def test_unknown_sender_with_a_located_prompt_does_not_block_current_input(self):
        for metadata in (dict(entrypoint='unknown'),dict(userType='internal'),dict(promptSource='system'),
                         dict(turnOrigin='human'),dict(origin={'kind':'human'}),dict(origin={'kind':'unknown'})):
            with self.subTest(metadata=metadata):
                event = self.stage(metadata=metadata)['input_event_id']
                self.assertFalse(self.reconcile()['pending_native_inputs'])
                self.assertEqual(self.binding()['input_event_id'], event)
                self.assertNotIn('context_only', self.binding())
                self.assertEqual(core.read_session_events(**self.coords)[-1]['actor'], 'unknown')

    def test_replacing_a_bound_prompt_with_non_input_content_cannot_authorize_a_disposition(self):
        event = self.stage('same', actor='human')['input_event_id']
        self.assertFalse(self.reconcile()['pending_native_inputs'])
        original = self.rows[3]
        replacements = [self.row('assistant', [dict(type='text', text='same')], uuid=original['uuid']),
                        dict(original, isVisibleInTranscriptOnly=True), dict(original, isMeta=True),
                        self.row('user', [dict(type='tool_result', tool_use_id='other', content='result'),
                                          dict(type='text', text='same')], uuid=original['uuid'])]
        for replacement in replacements:
            with self.subTest(replacement=replacement):
                self.rows[3] = replacement
                self.log.write_text(''.join(json.dumps(row) + '\n' for row in self.rows))
                with self.assertRaisesRegex(lifecycle.ContextSelectionRejected, 'bound input is unavailable'):
                    lifecycle.record_disposition(self.source, event, [self.choice])
        self.rows[3] = original
        self.log.write_text(''.join(json.dumps(row) + '\n' for row in self.rows))
        self.assert_disposition(lifecycle.record_disposition(self.source, event, [self.choice]), event, 4)

    def test_meta_sidechain_and_tool_result_rows_do_not_supply_a_prompt(self):
        for metadata in (dict(isMeta=True), dict(isSidechain=True), {}):
            with self.subTest(metadata=metadata):
                self.setUp()
                self.stage(metadata=metadata)
                if not metadata:
                    self.rows[-2]['message']['content'] = [dict(type='tool_result', tool_use_id='tool',
                                                               content='Continue the source comparison.')]
                    self.log.write_text(''.join(json.dumps(row)+'\n' for row in self.rows))
                self.assertTrue(self.reconcile()['pending_native_inputs'])
                with self.assertRaisesRegex(lifecycle.ContextSelectionRejected, 'Native content intake remains pending'):
                    self.binding()

    def test_notification_becomes_current_and_preserves_the_sdk_original(self):
        self.stage()
        self.reconcile()
        first = self.binding()
        staged = self.stage('<task-notification>peer result</task-notification>',
            metadata=dict(promptSource='system', turnOrigin='task_notification',
                          origin={'kind':'task-notification','producer':'session-task'}))
        self.assertFalse(self.reconcile()['pending_native_inputs'])
        self.assertEqual(self.binding()['input_event_id'], staged['input_event_id'])
        self.assertEqual(self.binding(first['input_event_id']), first)
        self.assertEqual(core.read_session_events(**self.coords)[-1]['actor'], 'notification')

    def test_app_event_becomes_current_and_preserves_the_sdk_original(self):
        self.stage()
        self.reconcile()
        first = self.binding()
        text = '<ci-monitor-event>Auto-fix enabled.</ci-monitor-event>'
        staged = stage_input(self.coords, self.log, text)
        event = dict(type='attachment', sessionId='current', entrypoint='sdk-cli', userType='external',
            uuid='app-event', isSidechain=False, attachment=dict(type='queued_command', commandMode='prompt', prompt=text,
                source_uuid='source', timestamp='2026-10-31T15:34:35Z', delivery_id='delivery'))
        self.append(event)
        self.append(input_id_row(event, staged))
        self.assertFalse(self.reconcile()['pending_native_inputs'])
        self.assertEqual(self.binding()['input_event_id'], staged['input_event_id'])
        self.assertEqual(self.binding(first['input_event_id']), first)
        self.assertEqual(core.read_session_events(**self.coords)[-1]['actor'], 'context')

    def test_ambiguous_mismatched_or_changed_append_source_cannot_bind_context(self):
        observation = self.stage()
        other = dict(self.rows[-2], uuid='second-prompt')
        self.append(other)
        self.append(input_id_row(other, observation))
        self.assertTrue(self.reconcile()['pending_native_inputs'])
        with self.assertRaises(lifecycle.ContextSelectionRejected): self.binding()
        del self.rows[-2:]
        self.rows[-2]['message']['content'] = 'Digest mismatch.'
        self.log.write_text(''.join(json.dumps(row)+'\n' for row in self.rows))
        self.assertTrue(self.reconcile()['pending_native_inputs'])
        self.rows[-2]['message']['content'] = 'Continue the source comparison.'
        self.rows[0]['message']['content'] += ' changed committed prefix'
        self.log.write_text(''.join(json.dumps(row)+'\n' for row in self.rows))
        self.assertTrue(self.reconcile()['pending_native_inputs'])

    def test_sdk_frozen_row_accepts_an_identical_replacement_and_rejects_prefix_changes(self):
        self.stage(); self.reconcile(); first = self.binding()
        self.append(self.row('user', 'Continue the source comparison.', entrypoint='sdk-cli',userType='external',promptSource='sdk',turnOrigin='sdk'))
        self.assertEqual(self.binding(first['input_event_id']), first)
        original = self.log.read_bytes()
        changed = original.replace(b'Earlier context',b'Altered context',1); self.log.write_bytes(changed)
        with self.assertRaises(lifecycle.ContextSelectionRejected): self.binding(first['input_event_id'])
        self.log.write_bytes(original)
        replacement = self.log.with_suffix('.replacement'); replacement.write_bytes(original); replacement.replace(self.log)
        self.assertEqual(self.binding(first['input_event_id']), first)

    def test_unstaged_repeated_native_row_cannot_substitute_the_frozen_sdk_input(self):
        text = 'Continue the source comparison.'
        observation = stage_input(self.coords, self.log, text, 'original')
        first = self.row('user', text, promptId='original', entrypoint='sdk-cli', userType='external',
                         promptSource='sdk', turnOrigin='sdk')
        self.append(first)
        self.append(dict(first, uuid='unstaged-repeat'))
        self.append(input_id_row(first, observation))
        self.assertFalse(self.reconcile()['pending_native_inputs'])
        with core._read_connection(self.fixture.root) as connection:
            locator = core._input_row_locator(connection, 'claude', 'current', observation['input_event_id'])
        self.assertEqual(locator['link_key'], first['uuid'])
        self.publish_call()
        receipt = lifecycle.record_disposition(self.source, None, [self.choice], project_replacements=True)
        self.assert_disposition(receipt, observation['input_event_id'], 4)

    def test_copied_native_transcript_cannot_substitute_the_sdk_original_owner(self):
        self.stage(); self.reconcile(); self.publish_call()
        other = Path(self.fixture.tmp.name) / 'other-claude'
        copied = other / 'projects' / 'native-project' / 'current.jsonl'; copied.parent.mkdir(parents=True)
        copied.write_bytes(self.log.read_bytes())
        with self.assertRaisesRegex(lifecycle.ContextSelectionRejected,
                'Current SDK context must use its exact original native row and full message'):
            lifecycle.record_disposition(dict(self.source,GHOST_ALICE_CLAUDE_DIR=str(other)),None,[self.choice],project_replacements=True)

    def test_pending_unknown_blocks_only_the_unnamed_context_binding_and_public_selectors_remain_pure(self):
        self.stage(); self.reconcile(); first = self.binding()
        self.publish_call(); receipt = lifecycle.record_disposition(self.source, None, [self.choice], project_replacements=True)
        self.complete_publication(receipt)
        self.stage('Unknown input.', metadata={'entrypoint':'unknown'})
        before = core.read_session_state(**self.coords)
        self.assertEqual(self.select().state, 'preserved')
        self.assertEqual(self.binding(first['input_event_id']), first)
        with self.assertRaises(lifecycle.ContextSelectionRejected): self.binding()
        self.assertEqual(core.read_session_state(**self.coords), before)

    def test_copied_sdk_state_without_native_context_records_has_no_binding(self):
        self.stage(); state = self.reconcile(); first = self.binding()
        copied = Path(self.fixture.tmp.name) / 'copied'
        paths = core.session_paths(copied,'claude','current'); paths['state'].parent.mkdir(parents=True)
        paths['state'].write_text(json.dumps(state))
        paths['events'].write_text(''.join(json.dumps(event)+'\n' for event in core.read_session_events(**self.coords)))
        core.migrate_session(root=copied,platform='claude',session_id='current')
        with self.assertRaises(completion.CompletionAssessmentError) as rejected:
            lifecycle.context_input_binding(dict(self.source,GHOST_ALICE_SESSION_INTENT_ROOT=str(copied)),first['input_event_id'])
        self.assertEqual(rejected.exception.reason, 'input-unavailable')

    def test_sdk_source_use_and_historical_judgment_share_context_only_binding(self):
        self.stage(); self.reconcile(); first = self.binding()
        source_file = Path(self.fixture.tmp.name) / 'source.json'; source_file.write_text(json.dumps({'needed':'Original source body.'}))
        observation = source_lookup.lookup(source_file,pointer='/needed')
        self.append(self.row('assistant',[dict(type='tool_use',id='lookup',name='Read',input={'file_path':str(source_file)})]))
        receipt = uses.record_use(self.source,first['input_event_id'],observation,purpose='Compare the original source.')
        self.append(self.row('user',[dict(type='tool_result',tool_use_id='lookup',content=json.dumps(dict(observation,use_reference=receipt['reference'])))]))
        self.append(self.row('assistant',[dict(type='text',text='The original supports the comparison.')]))
        self.stage('Next source decision.'); self.reconcile()
        judgment = uses.record_use_judgments(self.source,None,[dict(use_reference=receipt['reference'],disposition='omit',
            summary='Source comparison is complete.',next_need='Retrieve if the comparison changes.')])
        self.assertEqual(judgment['judgment_count'],1)
        inspected = []
        result = uses.select_uses(self.request(),self.fixture.root,self.home,platform='claude',session_id='current',_inspect=inspected)
        self.assertEqual(result.reason,'selection-inspected')
        self.assertEqual(inspected[0]['use_reference'],receipt['reference'])
        self.assertEqual(inspected[0]['disposition'],'omit')
        with closing(sqlite3.connect(self.fixture.root / 'ghost-state.sqlite3')) as tx:
            original = json.loads(tx.execute('SELECT payload_json FROM core_response_context_uses').fetchone()[0])
            self.assertEqual(original['input_binding'], first)

    def legacy_sdk(self, *, pending=False):
        """Write a 0.6.1 staging event and optionally its separate SDK context record."""
        text = 'Continue the source comparison.'
        path = str(self.log.resolve())
        stat = self.log.stat()
        before = self.log.read_bytes()
        identity = dict(device=stat.st_dev, inode=stat.st_ino)
        boundary = dict(path=path, **identity, offset=len(before), prefix_digest=hashlib.sha256(before).hexdigest())
        owner = dict(platform='claude', session_id='current')
        transport = dict(**owner, transport_observation_id='a' * 32)
        fingerprint = dict(input_digest=core.text_digest(text), input_char_count=len(text))
        observation = dict(**transport, **fingerprint, observed_at=core.utc_now(), native_prompt_id='legacy-prompt',
                           transcript_boundary=boundary)
        self.append(self.row('user', text, promptId='legacy-prompt', entrypoint='sdk-cli', userType='external',
                             promptSource='sdk', turnOrigin='sdk'))
        with core.storage_transaction(self.fixture.root) as connection:
            paths = core.session_paths(self.fixture.root, **owner)
            state = core._load_state_for_update(connection, paths, **owner)
            state.update(pending_native_inputs=[observation], intake_status='pending-native-origin')
            staged = core._write_state_and_event(connection, state,
                dict(**transport, **fingerprint, event='native-input-staged', ts=observation['observed_at'],
                     recording_path='hook'))
            if pending:
                return core.json_digest(dict(event='staged-input-recorded', **transport))
            event_id = core.json_digest(dict(event='context-input-resolved', **transport))
            state.update(pending_native_inputs=[], current_context_input_event_id=event_id, intake_status='context-only')
            cursor = hashlib.sha256(json.dumps([path, stat.st_dev, stat.st_ino]).encode()).hexdigest()
            row = dict(cursor_key=cursor, start_offset=len(before), end_offset=self.log.stat().st_size)
            resolved = core._write_state_and_event(connection, state, dict(**transport, event='native-input-resolved', ts=core.utc_now(),
                actor='sdk', native_row=row, input_event_id='', context_input_event_id=event_id))
            payload = dict(**owner, schema_version='context-input.v1', intent_root=str(self.fixture.root.resolve()),
                input_event_id=event_id, actor='sdk', observation=observation, native_row=row,
                native_source=source_reference.reference_source(path, appendable=True), native_file_identity=identity)
            connection.execute('INSERT INTO core_context_intakes VALUES (?,?,?,?,?,?)',
                               ('claude', 'current', event_id, json.dumps(payload), staged, resolved))
        return event_id

    def test_legacy_sdk_row_without_a_key_survives_an_equal_prompt_and_identical_replacement(self):
        event_id = self.legacy_sdk()
        with core._read_connection(self.fixture.root) as connection:
            locator = core._input_row_locator(connection, 'claude', 'current', event_id)
        self.assertIsNone(locator['link_key'])
        self.assertIsNone(locator['native_row'])
        self.append(self.row('user', self.rows[3]['message']['content'], promptSource='sdk', turnOrigin='sdk'))
        replacement = self.log.with_suffix('.replacement')
        replacement.write_bytes(self.log.read_bytes())
        replacement.replace(self.log)
        self.assertEqual(self.binding(event_id)['native_input_record'], 4)
        receipt = lifecycle.record_disposition(self.source, event_id, [self.choice])
        self.assert_disposition(receipt, event_id, 4)

    def test_legacy_sdk_authentication_survives_removal_of_the_imported_json_files(self):
        paths = core.session_paths(self.fixture.root, 'claude', 'current')
        paths['state'].parent.mkdir(parents=True)
        paths['state'].write_text(json.dumps(core.default_state('claude', 'current')))
        paths['events'].write_text('')
        core.migrate_session(**self.coords)
        event_id = self.legacy_sdk()
        paths['state'].unlink()
        paths['events'].unlink()
        with core.storage_transaction(self.fixture.root) as connection:
            self.assertIsNotNone(connection.execute('SELECT 1 FROM legacy_migrations').fetchone())
            connection.execute('DROP TABLE legacy_import_counts')
            binding = lifecycle.context_input_binding(self.source, event_id, transaction=connection)
        self.assertEqual((binding['input_event_id'], binding['native_input_record']), (event_id, 4))

    def test_legacy_sdk_original_must_be_readable_and_verified_before_row_selection(self):
        event_id = self.legacy_sdk()
        original = self.log.read_bytes()
        with patch.object(uses, '_bound_input_row', side_effect=AssertionError('Original not authenticated')):
            self.log.unlink()
            with self.assertRaises(FileNotFoundError):
                lifecycle.record_disposition(self.source, event_id, [self.choice])
            self.log.write_bytes(original.replace(b'Earlier', b'earlier', 1))
            with self.assertRaisesRegex(lifecycle.ContextSelectionRejected, 'Original SDK context intake is unverified'):
                lifecycle.record_disposition(self.source, event_id, [self.choice])

    def test_legacy_pending_sdk_gets_the_staged_event_id_and_actual_resolution_sequence(self):
        event_id = self.legacy_sdk(pending=True)
        state = core.reconcile_native_inputs(**self.coords)
        self.assertFalse(state['pending_native_inputs'])
        self.assertEqual(state['latest_input_event_id'], event_id)
        self.assertEqual(self.binding()['native_input_record'], 4)
        with core._read_connection(self.fixture.root) as connection:
            row = connection.execute('''SELECT c.input_event_id, c.staged_sequence, c.resolved_sequence, e.event_json
                FROM core_context_intakes c JOIN intent_events e ON e.sequence=c.resolved_sequence
                AND c.platform=e.platform AND c.session_id=e.session_id''').fetchone()
            self.assertEqual(row[:3], (event_id, 1, 4))
            resolved = json.loads(row[3])
            self.assertEqual((resolved['event'], resolved['input_event_id']), ('native-input-resolved', event_id))
            self.assertNotIn('context_input_event_id', resolved)
            self.assertEqual(resolved['link_key'], self.rows[3]['uuid'])

    def test_sdk_verification_rejects_unrelated_ids_or_sequences_for_all_three_formats(self):
        for version in ('legacy', 'legacy-pending', 'new'):
            with self.subTest(version=version):
                self.setUp()
                if version == 'new':
                    event_id = self.stage()['input_event_id']
                else:
                    event_id = self.legacy_sdk(pending=version == 'legacy-pending')
                core.reconcile_native_inputs(**self.coords)
                self.assertTrue(self.binding(event_id)['context_only'])
                with core.storage_transaction(self.fixture.root) as connection:
                    raw, staged, resolved = connection.execute(
                        'SELECT payload_json, staged_sequence, resolved_sequence FROM core_context_intakes').fetchone()
                    other_id = core.json_digest(dict(unrelated=version))
                    payload = dict(json.loads(raw), input_event_id=other_id)
                    connection.execute('INSERT INTO core_context_intakes VALUES (?,?,?,?,?,?)',
                                       ('claude', 'current', other_id, json.dumps(payload), staged, resolved))
                    with self.assertRaisesRegex(lifecycle.ContextSelectionRejected, 'Original SDK context intake is unverified'):
                        lifecycle.context_input_binding(self.source, other_id, transaction=connection)
                    # Corrupt only the sequence in a rollback-only savepoint of this fixture.
                    connection.execute('SAVEPOINT corrupt_sequence')
                    try:
                        connection.execute('DROP TRIGGER immutable_context_intake_update')
                        connection.execute('UPDATE core_context_intakes SET resolved_sequence=? WHERE input_event_id=?',
                                           (staged, event_id))
                        with self.assertRaisesRegex(lifecycle.ContextSelectionRejected, 'Original SDK context intake is unverified'):
                            lifecycle.context_input_binding(self.source, event_id, transaction=connection)
                    finally:
                        connection.execute('ROLLBACK TO corrupt_sequence')
                        connection.execute('RELEASE corrupt_sequence')

    def test_a_different_pending_observation_does_not_block_an_unnamed_current_binding(self):
        pending = stage_input(self.coords, self.log, 'Uncommitted input')
        latest = self.fixture.intake('Subsequent recorded input')
        self.assertEqual(self.binding()['input_event_id'], latest)
        self.assertEqual(self.binding(pending['input_event_id'])['input_event_id'], pending['input_event_id'])


if __name__ == '__main__':
    unittest.main()

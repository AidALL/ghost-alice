"""Claude native shapes and Anthropic wire contracts, using synthetic content."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_context_adapter as adapter
import native_transcript
import source_reference
import test_native_transcript as shapes
from symlink_testing import fixture_symlink


SESSION = shapes.SESSION
# Rows Claude Code 2.1.332 writes for a built-in slash command and its output.
COMMAND_NAME = ('<command-name>/model</command-name>\n            <command-message>model</command-message>\n'
                '            <command-args></command-args>')
COMMAND_OUTPUT = '<local-command-stdout>Set model to Default</local-command-stdout>'


def digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return 'sha256:' + hashlib.sha256(encoded).hexdigest()


def message(role, *blocks):
    return dict(type='message', role=role, content=list(blocks))


def text(value):
    return dict(type='text', text=value)


def linked(row, uuid, parent=None, **fields):
    """A transcript row at its place in the host's parentUuid chain."""
    return dict(row, uuid=uuid, parentUuid=parent, **fields)


def command_row(content, **fields):
    """A user row the host writes without the promptSource key and without running the prompt hook."""
    return dict(type='user', sessionId=SESSION, isSidechain=False, promptId='command',
                message=dict(role='user', content=content), **fields)


def interrupt(content='[Request interrupted by user]', **fields):
    return dict(type='user', sessionId=SESSION, isSidechain=False,
                message=dict(role='user', content=[text(content)]), **fields)


def answer(content, **fields):
    return dict(type='assistant', sessionId=SESSION, isSidechain=False,
                message=dict(role='assistant', content=[text(content)]), **fields)


def compact_summary(content, **fields):
    """The summary row the host writes after compaction; it is shown in the transcript only."""
    return dict(type='user', sessionId=SESSION, isSidechain=False, isCompactSummary=True,
                isVisibleInTranscriptOnly=True, message=dict(role='user', content=content), **fields)


def id_line_row(input_event_id, *, uuid, parent, before=(), after=()):
    """Claude Code 2.1.332 attachment row that carries the systemMessage of a UserPromptSubmit hook."""
    content = '\n'.join([*before, 'ghost-alice-input-id: ' + input_event_id, *after])
    return dict(type='attachment', sessionId=SESSION, entrypoint='sdk-cli', userType='external', isSidechain=False,
                uuid=uuid, parentUuid=parent,
                attachment=dict(type='hook_system_message', hookName='UserPromptSubmit',
                                hookEvent='UserPromptSubmit', toolUseID='hook-use', content=content))


def earlier_turns(count):
    """Typed prompts and their answers; twelve turns put more than 4096 bytes before the next row."""
    rows, parent = [], None
    for number in range(count):
        rows.append(linked(shapes.typed_human(f'Earlier request {number}.'), f'earlier-{number}', parent))
        parent = f'earlier-answer-{number}'
        rows.append(linked(answer(f'Earlier answer {number}. ' + 'x' * 200), parent, f'earlier-{number}'))
    return rows


def transcript_bytes(rows):
    return b''.join(json.dumps(row).encode() + b'\n' for row in rows)


def span(content, row):
    """(start, end) of the row's line in the transcript bytes."""
    line = json.dumps(row).encode() + b'\n'
    start = content.index(line)
    return start, start + len(line)


def tail_boundary(path, content, offset):
    """A boundary that records its position and the bytes before it."""
    return dict(path=str(path), offset=offset, **native_transcript.cursor_tail(content[:offset]))


def prefix_boundary(path, content, offset):
    """A boundary that records a digest of the whole prefix; its device and inode numbers are fixed values."""
    return dict(path=str(path), device=7, inode=9, offset=offset,
                prefix_digest=hashlib.sha256(content[:offset]).hexdigest())


def observation(content, boundary, **fields):
    return dict(input_digest=source_reference.text_digest(content), input_char_count=len(content),
                transcript_boundary=boundary, **fields)


class ClaudeContextAdapterTests(unittest.TestCase):
    def setUp(self):
        self.user_role_message = message('user', text('implement now\n'))
        self.thinking = dict(type='thinking', thinking='signed reasoning', signature='synthetic-signature')
        self.call = dict(type='tool_use', id='consumed', name='Read',
                         input={'file_path': '/fixture/source'}, caller={'type': 'direct'})
        self.result = dict(type='tool_result', tool_use_id='consumed', content='consumed body', is_error=False)
        self.answer = message('assistant', text('used earlier answer'))
        # Substitution fixtures are unsigned: retaining signature bytes while
        # editing their prefix did not establish Claude's binding contract.
        self.unsigned = text('unsigned pre-call context')
        self.originals = {1: self.user_role_message, 2: message('assistant', self.unsigned, self.call),
                          3: message('user', self.result), 4: self.answer}
        self.necessary = text('necessary original source\n' * 2000)
        self.request = dict(model='fixture', thinking={'type': 'disabled'}, metadata={'user_id': 'opaque-native-owner'},
                            system=[text('required system source')], messages=[
                                dict(role='user', content=copy.deepcopy(self.user_role_message['content'])),
                                dict(role='assistant', content=copy.deepcopy(self.originals[2]['content'])),
                                dict(role='user', content=[copy.deepcopy(self.result), self.necessary]),
                                dict(role='assistant', content=copy.deepcopy(self.answer['content']))])

    def choice(self, record=3, block_index=0, kind='output'):
        item = self.originals[record]
        block = item['content'][block_index]
        value = block['content'] if kind == 'output' else block
        return dict(record=record, block_index=block_index, kind=kind,
                    summary='The selected source was consumed.', next_need='Retrieve the original when needed.',
                    item_digest=digest(item), block_digest=digest(value), source_locator='/fixture/native.jsonl',
                    replacement_text='summary; original=/fixture/native.jsonl#record=%s,content=%s' % (record, block_index))

    def binding(self, value='implement now\n'):
        return dict(input_digest='sha256:' + hashlib.sha256(value.encode()).hexdigest(), input_char_count=len(value))

    def test_input_binding_matches_unique_whole_block_without_dropping_host_sibling(self):
        delivered_message = message('user', text('host guidance retained'), text('implement now\n'))
        self.assertEqual(adapter.bound_input_index([delivered_message], {1: delivered_message}, 1, self.binding()), 0)
        with self.assertRaises(adapter.NativeContextRejected):
            adapter.bound_input_index([message('user', text('implement now\n'), text('implement now\n'))], {1: delivered_message}, 1, self.binding())

    def test_input_binding_matches_exact_newline_joined_host_envelope(self):
        delivered_message = message('user', text('host guidance retained'), text('latest correction'))
        self.assertEqual(adapter.bound_input_index([delivered_message], {1: delivered_message}, 1, self.binding('host guidance retained\nlatest correction')), 0)
        with self.assertRaises(adapter.NativeContextRejected):
            adapter.bound_input_index([delivered_message], {1: delivered_message}, 1, self.binding('host guidance retained\n\nlatest correction'))

    def server_omit(self, request=None, choices=None):
        request = copy.deepcopy(self.request if request is None else request)
        selections = []
        adapter.request_apply(request, self.originals,
            [dict(self.choice(), disposition='omit')] if choices is None else choices, _inspect=selections)
        return adapter.server_context_omit(request, selections)

    def test_server_omit_preserves_signed_prefix_and_requests_only_selected_results(self):
        request = copy.deepcopy(self.request)
        request['thinking'] = {'type': 'adaptive'}
        request['messages'][1]['content'].insert(0, self.thinking)
        forwarded, observed, reason = self.server_omit(request)
        self.assertEqual(forwarded['messages'], request['messages'])
        self.assertEqual(forwarded['system'], request['system'])
        self.assertEqual(forwarded['thinking'], request['thinking'])
        edit = forwarded['context_management']['edits'][-1]
        self.assertEqual(edit['type'], 'clear_tool_uses_20250919')
        self.assertEqual(edit['keep'], {'type': 'tool_uses', 'value': 0})
        self.assertFalse(edit['clear_tool_inputs'])
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]['provider_application'], 'requested')
        self.assertEqual(reason, 'server-context-omit-requested')

    def replacement_case(self, carrier_name='Bash'):
        request = copy.deepcopy(self.request)
        request['thinking'] = {'type': 'adaptive'}
        request['messages'][1]['content'].insert(0, self.thinking)
        choice = dict(self.choice(), disposition='replace', reference=digest('Core current declaration'))
        inspected = []
        adapter.request_apply(request, self.originals, [choice], _inspect=inspected)
        projection = dict(schema_version='context-replacement-output.v1', context_reference=choice['reference'],
            replacements=[dict(record=choice['record'], block_index=choice['block_index'],
                summary=choice['summary'], next_need=choice['next_need'],
                original=choice['source_locator'] + '#record=3,content=0')])
        request['messages'].extend([
            dict(role='assistant', content=[dict(type='tool_use', id='publication', name=carrier_name,
                input={'command': 'publish already-required current selection'})]),
            dict(role='user', content=[dict(type='tool_result', tool_use_id='publication', content=[
                text('stdout before\n' + json.dumps({'receipt': projection, 'required': 'carrier wrapper'})),
                text('required carrier sibling')])]),
            dict(role='user', content=[text('latest user-role prompt remains unchanged')])])
        inspected[0]['replacement_context'] = dict(projection=projection,
            carrier=dict(message_index=5, wire_block_index=0, tool_use_id='publication'))
        return request, inspected

    def test_server_replace_uses_real_native_capsule_without_rewriting_signed_history(self):
        request, choices = self.replacement_case()
        before = copy.deepcopy(request)
        forwarded, observed, reason = adapter.server_context_omit(request, choices)
        self.assertEqual(reason, 'server-context-replace-requested')
        self.assertEqual(forwarded['messages'], before['messages'])
        self.assertEqual(forwarded['system'], before['system'])
        self.assertEqual(forwarded['thinking'], before['thinking'])
        self.assertEqual(request, before)
        edit = forwarded['context_management']['edits'][-1]
        self.assertEqual(edit['exclude_tools'], ['Bash'])
        self.assertEqual(edit['keep'], {'type': 'tool_uses', 'value': 0})
        self.assertFalse(edit['clear_tool_inputs'])
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]['disposition'], 'replace')
        self.assertEqual(observed[0]['replacement_carrier']['tool_use_id'], 'publication')
        self.assertEqual(observed[0]['provider_application'], 'requested')
        self.assertEqual(adapter.input_messages(forwarded['messages'])[-1][1],
            message('user', text('latest user-role prompt remains unchanged')))

    def test_server_replace_requires_exact_unique_capsule_and_complete_context_schema(self):
        request, choices = self.replacement_case()
        variants = []
        bare = copy.deepcopy(choices); bare[0].pop('replacement_context'); variants.append((request, bare))
        boolean = copy.deepcopy(choices); boolean[0]['replacement_context'] = True; variants.append((request, boolean))
        for field, value in (('summary', 'different conclusion'), ('next_need', 'different need'),
                             ('original', '/different/original'), ('record', 99), ('block_index', 1)):
            changed = copy.deepcopy(choices)
            changed[0]['replacement_context']['projection']['replacements'][0][field] = value
            candidate = copy.deepcopy(request)
            candidate['messages'][5]['content'][0]['content'][0]['text'] = json.dumps(changed[0]['replacement_context']['projection'])
            variants.append((candidate, changed))
        for field, value in (('schema_version', 'unknown-schema'), ('context_reference', digest('foreign declaration')),
                             ('unrecognized', 'unknown field')):
            changed = copy.deepcopy(choices); changed[0]['replacement_context']['projection'][field] = value
            candidate = copy.deepcopy(request)
            candidate['messages'][5]['content'][0]['content'][0]['text'] = json.dumps(changed[0]['replacement_context']['projection'])
            variants.append((candidate, changed))
        duplicate = copy.deepcopy(request)
        duplicate['messages'][5]['content'][0]['content'].append(text(json.dumps(choices[0]['replacement_context']['projection'])))
        variants.append((duplicate, choices))
        for index, (candidate, selected) in enumerate(variants):
            with self.subTest(variant=index):
                forwarded, observed, _ = adapter.server_context_omit(candidate, selected)
                self.assertEqual(forwarded, candidate)
                self.assertEqual(observed, [])

    def test_server_replace_protects_carrier_name_and_unselected_same_name_sources(self):
        request, choices = self.replacement_case(carrier_name='Read')
        forwarded, observed, reason = adapter.server_context_omit(request, choices)
        self.assertEqual(forwarded, request)
        self.assertEqual(observed, [])
        self.assertEqual(reason, 'server-context-name-scope-unrepresentable')
        request, choices = self.replacement_case()
        request['messages'].extend([
            dict(role='assistant', content=[dict(type='tool_use', id='needed', name='Read', input={})]),
            dict(role='user', content=[dict(type='tool_result', tool_use_id='needed', content='unselected required source')])])
        forwarded, observed, reason = adapter.server_context_omit(request, choices)
        self.assertEqual(forwarded, request)
        self.assertEqual(observed, [])
        self.assertEqual(reason, 'server-context-name-scope-unrepresentable')

    def test_server_replace_requires_a_later_unique_unsigned_carrier_pair(self):
        request, choices = self.replacement_case()
        variants = []
        missing = copy.deepcopy(request); missing['messages'][4]['content'] = [text('carrier call absent')]; variants.append(missing)
        duplicate = copy.deepcopy(request); duplicate['messages'][4]['content'] *= 2; variants.append(duplicate)
        signed = copy.deepcopy(request); signed['messages'][5]['content'][0]['signature'] = 'opaque'; variants.append(signed)
        mismatched = copy.deepcopy(request); mismatched['messages'][5]['content'][0]['tool_use_id'] = 'different'; variants.append(mismatched)
        reordered = copy.deepcopy(request)
        reordered['messages'][4], reordered['messages'][5] = reordered['messages'][5], reordered['messages'][4]
        variants.append(reordered)
        earlier = copy.deepcopy(request)
        earlier['messages'] = [*earlier['messages'][4:6], *earlier['messages'][:4], earlier['messages'][6]]
        early_choices = copy.deepcopy(choices)
        early_choices[0]['message_index'] = 4
        early_choices[0]['replacement_context']['carrier']['message_index'] = 1
        for index, candidate in enumerate(variants):
            with self.subTest(variant=index):
                forwarded, observed, _ = adapter.server_context_omit(candidate, choices)
                self.assertEqual(forwarded, candidate)
                self.assertEqual(observed, [])
        forwarded, observed, _ = adapter.server_context_omit(earlier, early_choices)
        self.assertEqual(forwarded, earlier)
        self.assertEqual(observed, [])

    def test_server_replace_carrier_cannot_be_cleared_and_independent_omit_continues(self):
        request, choices = self.replacement_case()
        choices.append(dict(kind='output', disposition='omit', message_index=5, wire_block_index=0))
        forwarded, observed, reason = adapter.server_context_omit(request, choices)
        self.assertEqual(reason, 'server-context-replace-requested')
        self.assertEqual(forwarded['context_management']['edits'][-1]['exclude_tools'], ['Bash'])
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]['tool_use_id'], 'consumed')
        request, choices = self.replacement_case()
        choices[0].pop('replacement_context')
        request['messages'].extend([
            dict(role='assistant', content=[dict(type='tool_use', id='independent', name='Search', input={})]),
            dict(role='user', content=[dict(type='tool_result', tool_use_id='independent', content='used independent source')])])
        choices.append(dict(kind='output', disposition='omit', message_index=8, wire_block_index=0))
        forwarded, observed, reason = adapter.server_context_omit(request, choices)
        self.assertEqual(reason, 'server-context-omit-requested')
        self.assertEqual(forwarded['context_management']['edits'][-1]['exclude_tools'], ['Bash', 'Read'])
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]['tool_use_id'], 'independent')

    def test_server_omit_matches_native_direct_caller_omitted_by_host_replay(self):
        request = copy.deepcopy(self.request)
        request['thinking'] = {'type': 'adaptive'}
        request['messages'][1]['content'][-1].pop('caller')
        forwarded, observed, reason = self.server_omit(request)
        self.assertEqual(reason, 'server-context-omit-requested')
        self.assertEqual(len(observed), 1)
        self.assertEqual(forwarded['messages'], request['messages'])
        self.assertEqual(self.call['caller'], {'type': 'direct'})

    def input_omit_choice(self):
        return dict(self.choice(), disposition='omit', clear_tool_inputs=True,
                    call_record=2, call_block_index=1, call_digest=digest(self.call))

    def test_server_omit_inputs_requires_explicit_authenticated_combined_scope(self):
        request = dict(self.request, thinking={'type': 'adaptive'})
        forwarded, observed, reason = self.server_omit(request, [self.input_omit_choice()])
        self.assertEqual(reason, 'server-context-omit-requested')
        self.assertTrue(forwarded['context_management']['edits'][-1]['clear_tool_inputs'])
        self.assertEqual(forwarded['messages'], request['messages'])
        self.assertTrue(observed[0]['clear_tool_inputs'])

    def test_input_omit_stale_call_binding_and_client_only_path_preserve_inputs(self):
        choice = self.input_omit_choice()
        forwarded, observed, _ = self.server_omit(choices=[dict(choice, call_digest=digest({}))])
        self.assertEqual(forwarded, self.request)
        self.assertEqual(observed, [])
        with self.assertRaises(adapter.NativeContextRejected):
            self.apply(choices=[choice])

    def test_server_omit_mixed_eligible_input_scopes_are_not_broadened(self):
        request = copy.deepcopy(self.request)
        request['messages'].extend([
            dict(role='assistant', content=[dict(type='tool_use', id='other', name='Other', input={})]),
            dict(role='user', content=[dict(type='tool_result', tool_use_id='other', content='other')])])
        inspected = []
        adapter.request_apply(request, self.originals, [self.input_omit_choice()], _inspect=inspected)
        inspected.append(dict(kind='output', disposition='omit', message_index=5, wire_block_index=0))
        forwarded, observed, reason = adapter.server_context_omit(request, inspected)
        self.assertEqual(forwarded, request)
        self.assertEqual(observed, [])
        self.assertEqual(reason, 'server-context-input-scope-unrepresentable')

    def test_pair_matching_protects_other_caller_semantics_and_arguments(self):
        for caller in ({'type': 'code_execution_20260120', 'tool_id': 'execution'},
                       {'type': 'direct', 'unknown': True}):
            request = copy.deepcopy(self.request)
            request['messages'][1]['content'][-1]['caller'] = caller
            with self.subTest(caller=caller):
                forwarded, observed, _ = self.server_omit(request)
                self.assertEqual(forwarded, request)
                self.assertEqual(observed, [])
        request = copy.deepcopy(self.request)
        request['messages'][1]['content'][-1].pop('caller')
        request['messages'][1]['content'][-1]['input']['file_path'] = '/different'
        forwarded, observed, _ = self.server_omit(request)
        self.assertEqual(forwarded, request)
        self.assertEqual(observed, [])

    def test_server_omit_protects_unselected_other_tool_name(self):
        request = copy.deepcopy(self.request)
        request['messages'].extend([
            dict(role='assistant', content=[dict(type='tool_use', id='needed', name='Bash', input={})]),
            dict(role='user', content=[dict(type='tool_result', tool_use_id='needed', content='needed output')])])
        forwarded, observed, _ = self.server_omit(request)
        self.assertEqual(forwarded['context_management']['edits'][-1]['exclude_tools'], ['Bash'])
        self.assertEqual(forwarded['messages'], request['messages'])
        self.assertEqual(len(observed), 1)

    def test_server_omit_preserves_same_name_necessary_result(self):
        request = copy.deepcopy(self.request)
        request['messages'].extend([
            dict(role='assistant', content=[dict(type='tool_use', id='needed', name='Read', input={})]),
            dict(role='user', content=[dict(type='tool_result', tool_use_id='needed', content='needed output')])])
        forwarded, observed, reason = self.server_omit(request)
        self.assertEqual(forwarded, request)
        self.assertEqual(observed, [])
        self.assertEqual(reason, 'server-context-name-scope-unrepresentable')

    def test_server_omit_preserves_unknown_or_existing_tool_clear_policy(self):
        for policy in ({'unknown': True}, {'edits': [{'type': 'clear_tool_uses_20250919'}]},
                       {'edits': [{'type': 'compact_20260112'}]}):
            request = dict(self.request, context_management=policy)
            with self.subTest(policy=policy):
                forwarded, observed, _ = self.server_omit(request)
                self.assertEqual(forwarded, request)
                self.assertEqual(observed, [])

    def test_server_omit_retains_host_thinking_policy_without_changing_it(self):
        policy = {'edits': [{'type': 'clear_thinking_20251015', 'keep': 'all'}]}
        request = dict(self.request, context_management=policy)
        forwarded, _, _ = self.server_omit(request)
        self.assertEqual(forwarded['context_management']['edits'][0], policy['edits'][0])

    def test_server_omit_rejects_compaction_and_prior_text_selections(self):
        compact = dict(self.request)
        compact['messages'] = [dict(role='assistant', content=[dict(type='compaction', content='summary', signature='opaque')])] + compact['messages']
        for request, choices in [(compact, None), (self.request, [dict(self.choice(4, 0, 'assistant'), disposition='omit')])]:
            with self.subTest(request=request):
                forwarded, observed, _ = self.server_omit(request, choices)
                self.assertEqual(forwarded, request)
                self.assertEqual(observed, [])

    def apply(self, choices=None, request=None, originals=None):
        return adapter.request_apply(request or self.request, originals or self.originals,
                                     [self.choice()] if choices is None else choices)

    def test_native_records_normalize_observed_envelopes_without_metadata(self):
        # Shapes inspected at records 5/25/26/29/35 of the existing native log:
        # string user content, signed thinking, tool_use caller, tool_result string, text.
        rows = [dict(type='file-history-snapshot', snapshot={}),
                dict(type='user', sessionId='exact-session', message=dict(role='user', content='implement now\n')),
                dict(type='assistant', message=dict(role='assistant', content=[self.thinking],
                                                   model='native-model', usage={'input_tokens': 123})),
                dict(type='assistant', message=dict(role='assistant', content=[self.call])),
                dict(type='user', message=dict(role='user', content=[self.result])),
                dict(type='assistant', message=dict(role='assistant', content=self.answer['content']))]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'exact-session.jsonl'
            path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            from text_lines import committed_records
            records = adapter.native_records_from_rows(committed_records(path.read_bytes()))
        self.assertEqual(set(records), {2, 3, 4, 5, 6})
        self.assertEqual(records[2], self.user_role_message)
        self.assertEqual(records[3], message('assistant', self.thinking))
        self.assertEqual(records[4], message('assistant', self.call))
        self.assertEqual(records[5], message('user', self.result))
        self.assertEqual(records[6], self.answer)
        self.assertNotIn('model', records[3])
        self.assertNotIn('usage', records[3])

    def test_omit_unsigned_tool_result_preserves_envelope_and_necessary_siblings(self):
        choice = dict(self.choice(), disposition='omit', replacement_text='')
        forwarded, observations = self.apply([choice])
        self.assertEqual(forwarded['messages'][2]['content'], [dict(self.result, content=''), self.necessary])
        self.assertEqual(forwarded['messages'][:2], self.request['messages'][:2])
        self.assertEqual(observations[0]['disposition'], 'omit')
        self.assertNotIn('original=/fixture', json.dumps(forwarded))

    def test_omit_two_prior_blocks_groups_removal_and_preserves_unknown_sibling(self):
        original = message('assistant', text('used first'), text('used second'),
                           dict(type='future-block', opaque='retain'), text('necessary'))
        self.originals[4] = original
        self.request['messages'][3]['content'] = copy.deepcopy(original['content'])
        self.request['messages'].append(dict(role='user', content='latest user-role prompt'))
        choices = [dict(self.choice(4, index, 'assistant'), disposition='omit', replacement_text='')
                   for index in (0, 1)]
        forwarded, observations = self.apply(choices)
        self.assertEqual(forwarded['messages'][3]['content'], original['content'][2:])
        self.assertEqual(forwarded['messages'][-1], self.request['messages'][-1])
        self.assertEqual(len(observations), 2)

    def test_omit_single_prior_text_removes_message_but_preserves_latest_user_role_prompt_and_unknown_metadata(self):
        self.request['messages'].append(dict(role='user', content='latest user-role prompt'))
        choice = dict(self.choice(4, 0, 'assistant'), disposition='omit', replacement_text='')
        forwarded, observations = self.apply([choice])
        self.assertEqual(forwarded['messages'], self.request['messages'][:3] + self.request['messages'][4:])
        self.assertEqual(len(observations), 1)
        self.request['messages'][3]['opaque_metadata'] = {'retain': True}
        forwarded, observations = self.apply([choice])
        self.assertEqual(forwarded, self.request)
        self.assertEqual(observations, [])
        current = dict(self.choice(1, 0, 'message'), disposition='omit', replacement_text='')
        request = copy.deepcopy(self.request)
        request['messages'] = [request['messages'][0]]
        forwarded, observations = self.apply([current], request=request)
        self.assertEqual(forwarded, request)
        self.assertEqual(observations, [])

    def test_hook_transcript_path_accepts_either_spelling_of_an_absolute_path(self):
        path = str(Path(tempfile.gettempdir()).resolve() / '한글.jsonl')
        for key in ('transcript_path', 'transcriptPath'):
            with self.subTest(key=key):
                self.assertEqual(adapter.hook_transcript_path({key: path}), path)
                for invalid in (None, 1, Path(path), '', 'relative.jsonl'):
                    self.assertIsNone(adapter.hook_transcript_path({key: invalid}))
        self.assertIsNone(adapter.hook_transcript_path({}))
        self.assertEqual(adapter.hook_transcript_path(dict(transcript_path=path, transcriptPath='/other')), path)
        self.assertIsNone(adapter.hook_transcript_path(dict(transcript_path='relative', transcriptPath=path)))

    def test_native_path_requires_unique_exact_session(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            first = home / 'projects' / 'one' / 'exact-session.jsonl'
            first.parent.mkdir(parents=True)
            first.write_text('{}\n')
            (first.parent / 'prefix-exact-session.jsonl').write_text('{}\n')
            self.assertEqual(adapter.native_path(home, 'exact-session'), str(first.resolve()))
            self.assertIsNone(adapter.native_path(home, 'missing-session'))
            second = home / 'projects' / 'two' / first.name
            second.parent.mkdir(parents=True)
            second.write_text('{}\n')
            self.assertIsNone(adapter.native_path(home, 'exact-session'))
            with self.assertRaises(adapter.NativeContextRejected):
                adapter.native_path(home, '../exact-session')

    def test_bound_input_uses_native_boundary_without_classifying_notification_text(self):
        items = dict(self.originals, **{})
        items[5] = message('user', text('ordinary notification text'))
        items[6] = message('user', dict(type='tool_result', tool_use_id='other', content='tool output'))
        self.assertEqual(adapter.bound_input_index(list(items.values()), items, 1, self.binding()), 0)
        literal = '<task-notification>text typed by a person</task-notification>'
        human = message('user', text(literal))
        self.assertEqual(adapter.bound_input_index([human], {1: human}, 1, self.binding(literal)), 0)

    def test_bound_input_rejects_unrecorded_later_prompt_and_missing_current_original(self):
        items = dict(self.originals)
        items[7] = message('user', text('new user-role prompt'))
        with self.assertRaises(adapter.NativeContextRejected):
            adapter.bound_input_index(list(items.values()), self.originals, 1, self.binding())
        with self.assertRaises(adapter.NativeContextRejected):
            adapter.bound_input_index(list(self.originals.values()), items, 7, self.binding('new user-role prompt'))

    def test_bound_input_preserves_unicode_and_whitespace(self):
        value = '한글 α\n '
        item = message('user', text(value))
        self.assertEqual(adapter.bound_input_index([item], {1: item}, 1, self.binding(value)), 0)
        wrong = self.binding(value)
        wrong['input_char_count'] += 1
        with self.assertRaises(adapter.NativeContextRejected):
            adapter.bound_input_index([item], {1: item}, 1, wrong)

    def test_bound_input_rejects_ambiguous_equal_notification_and_changed_image(self):
        items = {1: self.user_role_message, 2: copy.deepcopy(self.user_role_message)}
        for wire in (list(items.values()), [items[2]]):
            with self.subTest(wire=wire):
                with self.assertRaises(adapter.NativeContextRejected):
                    adapter.bound_input_index(wire, items, 1, self.binding())
        image = dict(type='image', source=dict(type='base64', media_type='image/png', data='original'))
        delivered_message = message('user', text('implement now\n'), image)
        changed = copy.deepcopy(delivered_message)
        changed['content'][1]['source']['data'] = 'changed'
        with self.assertRaises(adapter.NativeContextRejected):
            adapter.bound_input_index([changed], {1: delivered_message}, 1, self.binding())


    def test_pairing_preserves_the_native_reader_support_for_string_messages(self):
        originals = copy.deepcopy(self.originals)
        originals[1]['content'] = 'implement now\n'
        updated, observations = self.apply(originals=originals)
        self.assertEqual(len(observations), 1)
        self.assertNotEqual(updated, self.request)


    def test_selected_value_supports_native_text_and_result_content(self):
        self.assertEqual(adapter.selected_value(self.answer, self.choice(4, kind='assistant')), self.answer['content'][0])
        self.assertEqual(adapter.selected_value(self.user_role_message, self.choice(1, kind='message')), self.user_role_message['content'][0])
        self.assertEqual(adapter.selected_value(self.originals[3], self.choice()), 'consumed body')

    def test_unknown_exchange_and_signed_reasoning_are_explicitly_rejected(self):
        for kind in ('exchange', 'unknown'):
            with self.subTest(kind=kind), self.assertRaises(adapter.NativeContextRejected):
                adapter.selected_value(self.originals[3], dict(kind=kind, block_index=0))
        with self.assertRaises(adapter.NativeContextRejected):
            adapter.selected_value(message('assistant', self.thinking), dict(kind='assistant', block_index=0))
        with self.assertRaises(adapter.NativeContextRejected):
            adapter.selected_value(self.user_role_message, dict(kind='assistant', block_index=0))

    def test_merged_result_replacement_preserves_id_error_and_necessary_siblings(self):
        before_request, before_originals = copy.deepcopy(self.request), copy.deepcopy(self.originals)
        choice = self.choice()
        updated, observations = self.apply([choice])
        expected = dict(self.result, content=choice['replacement_text'])
        self.assertEqual(updated['messages'][2]['content'], [expected, self.necessary])
        self.assertEqual(updated['messages'][1], self.request['messages'][1])
        self.assertEqual(updated['system'], self.request['system'])
        self.assertEqual(self.request, before_request)
        self.assertEqual(self.originals, before_originals)
        self.assertIsNot(updated, self.request)
        self.assertEqual(len(observations), 1)
        observed = observations[0]
        self.assertEqual((observed['record'], observed['block_index'], observed['kind']), (3, 0, 'output'))
        self.assertEqual(observed['source_locator'], choice['source_locator'])
        self.assertEqual(observed['original_block_digest'], choice['block_digest'])
        self.assertEqual(observed['forwarded_block_digest'], digest(choice['replacement_text']))
        self.assertNotEqual(observed['original_semantic_block_digest'], observed['forwarded_semantic_block_digest'])

    def test_unsigned_merged_assistant_text_replacement_preserves_unknown_sibling(self):
        unknown = dict(type='future-block', opaque={'signature': 'untouched'})
        self.request['messages'][3]['content'] = [copy.deepcopy(self.unsigned), self.necessary,
                                                  copy.deepcopy(self.answer['content'][0]), unknown]
        updated, observations = self.apply([self.choice(4, kind='assistant')])
        expected = copy.deepcopy(self.request)
        expected['messages'][3]['content'][2]['text'] = self.choice(4, kind='assistant')['replacement_text']
        self.assertEqual(updated, expected)
        self.assertEqual(len(observations), 1)

    def test_message_replacement_preserves_user_role(self):
        choice = self.choice(1, kind='message')
        updated, observations = self.apply([choice])
        self.assertEqual(updated['messages'][0], dict(role='user', content=[text(choice['replacement_text'])]))
        self.assertEqual(len(observations), 1)

    def test_unique_match_is_scoped_to_native_role(self):
        self.request['messages'][2]['content'].append(copy.deepcopy(self.answer['content'][0]))
        updated, observations = self.apply([self.choice(4, kind='assistant')])
        self.assertEqual(updated['messages'][2], self.request['messages'][2])
        self.assertEqual(len(observations), 1)

    def test_cache_control_is_ignored_for_matching_and_preserved_on_replacement(self):
        self.request['messages'][2]['content'][0]['cache_control'] = {'type': 'ephemeral', 'ttl': '1h'}
        self.request['messages'][1]['content'][1]['cache_control'] = {'type': 'ephemeral'}
        updated, observations = self.apply()
        self.assertEqual(updated['messages'][2]['content'][0]['cache_control'], {'type': 'ephemeral', 'ttl': '1h'})
        self.assertEqual(updated['messages'][1], self.request['messages'][1])
        self.assertEqual(len(observations), 1)

    def test_tool_result_block_list_is_replaced_as_declared_content(self):
        blocks = [text('consumed text'), dict(type='image', source={'type': 'base64', 'media_type': 'image/png', 'data': 'fixture'})]
        self.originals[3]['content'][0]['content'] = blocks
        self.request['messages'][2]['content'][0]['content'] = copy.deepcopy(blocks)
        self.request['messages'][2]['content'][0]['is_error'] = self.originals[3]['content'][0]['is_error'] = True
        choice = self.choice()
        updated, observations = self.apply([choice])
        self.assertEqual(updated['messages'][2]['content'][0]['content'], choice['replacement_text'])
        self.assertIs(updated['messages'][2]['content'][0]['is_error'], True)
        self.assertEqual(len(observations), 1)

    def test_changed_original_item_preserves_request_without_observations(self):
        choice = self.choice()
        self.originals[3]['content'][0]['content'] = 'changed original'
        updated, observations = self.apply([choice])
        self.assertEqual(updated, self.request)
        self.assertEqual(observations, [])

    def test_changed_original_value_digest_preserves_request_without_observations(self):
        choice = self.choice()
        choice['block_digest'] = digest('other content')
        updated, observations = self.apply([choice])
        self.assertEqual(updated, self.request)
        self.assertEqual(observations, [])

    def test_ambiguous_text_match_preserves_request_without_observations(self):
        self.request['messages'][3]['content'].append(copy.deepcopy(self.answer['content'][0]))
        updated, observations = self.apply([self.choice(4, kind='assistant')])
        self.assertEqual(updated, self.request)
        self.assertEqual(observations, [])

    def test_duplicate_paired_tool_ids_preserve_request_without_observations(self):
        for side in ('native-call', 'native-result', 'wire-call', 'wire-result'):
            with self.subTest(side=side):
                originals, request = copy.deepcopy(self.originals), copy.deepcopy(self.request)
                if side == 'native-call':
                    originals[2]['content'].append(copy.deepcopy(self.call))
                elif side == 'native-result':
                    originals[5] = message('user', copy.deepcopy(self.result))
                elif side == 'wire-call':
                    request['messages'][1]['content'].append(copy.deepcopy(self.call))
                else:
                    request['messages'][2]['content'].append(copy.deepcopy(self.result))
                updated, observations = self.apply(request=request, originals=originals)
                self.assertEqual(updated, request)
                self.assertEqual(observations, [])

    def test_missing_or_reordered_tool_call_preserves_request(self):
        for mode in ('missing', 'reordered'):
            with self.subTest(mode=mode):
                request = copy.deepcopy(self.request)
                if mode == 'missing':
                    del request['messages'][1]
                else:
                    request['messages'][1], request['messages'][2] = request['messages'][2], request['messages'][1]
                updated, observations = self.apply(request=request)
                self.assertEqual(updated, request)
                self.assertEqual(observations, [])

    def test_semantic_tool_input_cache_control_is_not_transport_metadata(self):
        self.originals[2]['content'][1]['input']['cache_control'] = 'semantic argument'
        self.request['messages'][1]['content'][1]['input']['cache_control'] = 'different argument'
        updated, observations = self.apply()
        self.assertEqual(updated, self.request)
        self.assertEqual(observations, [])

    def test_two_original_text_records_can_map_to_one_merged_wire_message(self):
        self.originals[5] = message('assistant', text('second consumed answer'))
        self.request['messages'][3]['content'].append(copy.deepcopy(self.originals[5]['content'][0]))
        choices = [self.choice(4, kind='assistant'), self.choice(5, kind='assistant')]
        updated, observations = self.apply(choices)
        self.assertEqual([block['text'] for block in updated['messages'][3]['content']],
                         [choice['replacement_text'] for choice in choices])
        self.assertEqual(len(observations), 2)

    def test_duplicate_selections_cannot_overwrite_the_same_wire_block(self):
        updated, observations = self.apply([self.choice(), self.choice()])
        self.assertEqual(updated, self.request)
        self.assertEqual(observations, [])

    def test_no_selections_return_an_independent_copy(self):
        updated, observations = self.apply([])
        self.assertEqual(updated, self.request)
        self.assertIsNot(updated['messages'][0], self.request['messages'][0])
        self.assertEqual(observations, [])

    def test_unknown_request_selection_is_rejected_before_changes(self):
        choices = [self.choice(), dict(self.choice(), kind='unknown')]
        before = copy.deepcopy(self.request)
        with self.assertRaises(adapter.NativeContextRejected):
            self.apply(choices)
        self.assertEqual(self.request, before)

    def test_structured_unknown_selection_kind_uses_declared_rejection(self):
        with self.assertRaises(adapter.NativeContextRejected):
            self.apply([dict(self.choice(), kind={'unsupported': 'value'})])

    def test_structured_unknown_wire_type_remains_intact(self):
        unknown = dict(type={'future': 'structured-tag'}, opaque='retained')
        self.request['messages'][2]['content'].append(unknown)
        updated, observations = self.apply()
        self.assertEqual(updated['messages'][2]['content'][-1], unknown)
        self.assertEqual(len(observations), 1)

    def assert_prefix_selection_rejected(self, request, choices=None, originals=None, dispositions=('replace', 'omit')):
        originals = self.originals if originals is None else originals
        before_request, before_originals = copy.deepcopy(request), copy.deepcopy(originals)
        for disposition in dispositions:
            with self.subTest(disposition=disposition):
                selected = [dict(choice, disposition=disposition)
                            for choice in ([self.choice()] if choices is None else choices)]
                with self.assertRaisesRegex(adapter.NativeContextRejected, 'signed-prefix-selection-unsupported'):
                    self.apply(choices=selected, request=request, originals=originals)
                self.assertEqual(request, before_request)
                self.assertEqual(originals, before_originals)

    def test_same_tool_needed_results_around_selected_middle_before_later_thinking_are_unsupported(self):
        originals = copy.deepcopy(self.originals)
        request = copy.deepcopy(self.request)
        first_call, last_call = [dict(self.call, id=identifier) for identifier in ('needed-A', 'needed-C')]
        first_result, last_result = [dict(self.result, tool_use_id=identifier, content='needed ' + identifier)
                                     for identifier in ('needed-A', 'needed-C')]
        originals[2]['content'] = [first_call, copy.deepcopy(self.call), last_call]
        originals[3]['content'] = [first_result, copy.deepcopy(self.result), last_result]
        originals[5] = message('assistant', copy.deepcopy(self.thinking))
        request['messages'][1]['content'] = copy.deepcopy(originals[2]['content'])
        request['messages'][2]['content'] = copy.deepcopy(originals[3]['content'])
        request['messages'].append(dict(role='assistant', content=[copy.deepcopy(self.thinking)]))
        original = originals[3]
        choice = dict(self.choice(), block_index=1, item_digest=digest(original),
                      block_digest=digest(original['content'][1]['content']))
        self.assert_prefix_selection_rejected(request, [choice], originals)

    def test_prior_unsigned_text_before_later_thinking_is_unsupported(self):
        request = copy.deepcopy(self.request)
        request['messages'].append(dict(role='assistant', content=[copy.deepcopy(self.thinking)]))
        self.assert_prefix_selection_rejected(request, [self.choice(1, kind='message')], dispositions=('replace',))
        self.assert_prefix_selection_rejected(request, [self.choice(4, kind='assistant')])

    def test_thinking_capable_initial_request_is_unsupported_without_existing_signed_blocks(self):
        for kind in ('enabled', 'adaptive', 'between_tools'):
            with self.subTest(kind=kind):
                request = dict(copy.deepcopy(self.request), thinking={'type': kind})
                self.assert_prefix_selection_rejected(request)

    def test_missing_or_unknown_thinking_on_first_request_does_not_imply_disabled(self):
        for configuration in ('absent', None, {}, {'type': 'future'}, {'type': {'unknown': True}}):
            with self.subTest(configuration=configuration):
                request = copy.deepcopy(self.request)
                if configuration == 'absent':
                    del request['thinking']
                else:
                    request['thinking'] = configuration
                self.assert_prefix_selection_rejected(request)

    def test_thinking_redacted_compaction_and_unknown_top_level_signed_blocks_are_unsupported(self):
        blocks = [self.thinking, dict(type='redacted_thinking', data='opaque'),
                  dict(type='compaction', content='signed summary'),
                  dict(type='future-block', signature='opaque unknown binding')]
        for block in blocks:
            with self.subTest(block=block['type']):
                request = copy.deepcopy(self.request)
                request['messages'].append(dict(role='assistant', content=[copy.deepcopy(block)]))
                self.assert_prefix_selection_rejected(request)

    def test_signed_system_block_is_unsupported_but_tool_input_signature_is_semantic_data(self):
        request = copy.deepcopy(self.request)
        request['system'].append(dict(type='future-block', signature='opaque'))
        self.assert_prefix_selection_rejected(request)
        self.call['input']['signature'] = 'ordinary tool argument'
        self.request['messages'][1]['content'][1]['input']['signature'] = 'ordinary tool argument'
        updated, observations = self.apply()
        self.assertNotEqual(updated, self.request)
        self.assertEqual(len(observations), 1)

    def test_signed_prefix_without_matching_changes_retains_existing_no_change_behavior(self):
        request = copy.deepcopy(self.request)
        request['messages'].append(dict(role='assistant', content=[copy.deepcopy(self.thinking)]))
        for choices in ([], [dict(self.choice(), block_digest=digest('stale'))]):
            with self.subTest(choices=choices):
                updated, observations = self.apply(choices=choices, request=request)
                self.assertEqual(updated, request)
                self.assertEqual(observations, [])
        del request['messages'][1]
        updated, observations = self.apply(request=request)
        self.assertEqual(updated, request)
        self.assertEqual(observations, [])


class InputRowShapeTests(unittest.TestCase):
    """Row judgments read the host's markers on a row and never who sent it."""

    NOTIFICATION = dict(kind='task-notification', producer='session-task')
    IMAGE = dict(type='image', source=dict(type='base64', media_type='image/png', data='iVBORw0KGgo='))

    def notification_attachment(self):
        return shapes.queued(dict(type='queued_command', commandMode='task-notification', origin=self.NOTIFICATION,
                                  prompt='<task-notification>done</task-notification>'))

    def prompt_attachments(self):
        """queued_command rows whose prompt is text or a block list, in each mode and origin the host writes."""
        def queued(**attachment):
            return shapes.queued(dict(type='queued_command', **attachment))
        return {
            'human': shapes.queued_human(),
            'human with an image': shapes.queued_human_with_image(),
            'human with a meta attachment': shapes.queued(dict(shapes.queued_human()['attachment'], isMeta=True)),
            'human on a meta row': dict(shapes.queued_human(), isMeta=True),
            'app event without origin': shapes.queued_app_event(),
            'peer hand-back': shapes.queued_peer(),
            'agent origin': queued(commandMode='prompt', origin=dict(kind='agent'), prompt='Agent note.'),
            'queued task notification': self.notification_attachment(),
            'queued task notification on a meta row': dict(self.notification_attachment(), isMeta=True),
            'retry without origin': queued(commandMode='prompt', prompt='Try again', rowSource='local'),
            'mode this reader does not know': queued(commandMode='bash', prompt='ls'),
            'no mode': queued(prompt='No mode.'),
            'queued image only': queued(commandMode='prompt', origin=dict(kind='human'), prompt=[self.IMAGE]),
        }

    def other_attachments(self):
        def queued(**attachment):
            return shapes.queued(dict(type='queued_command', commandMode='prompt', **attachment))
        return {
            'sidechain': dict(shapes.queued_human(), isSidechain=True),
            'no prompt': queued(),
            'prompt number': queued(prompt=5),
            'prompt object': queued(prompt=text('x')),
            'block without type': queued(prompt=[dict(text='x')]),
            'hook message': id_line_row('gaid-1', uuid='line', parent='prompt'),
            'another attachment type with a prompt': shapes.queued(dict(type='edited_text_file', prompt='Text.')),
            'no attachment': dict(type='attachment', sessionId=SESSION, isSidechain=False),
        }

    def prompt_user_rows(self):
        notification = dict(shapes.typed_human(), promptSource='system', turnOrigin='task_notification',
                            origin=self.NOTIFICATION)
        return {
            'typed prompt': shapes.typed_human(),
            'image only': dict(shapes.typed_human(), message=dict(role='user', content=[self.IMAGE])),
            'turn the SDK started': shapes.desktop_sdk(),
            'task notification': notification,
            'task notification with meta': dict(notification, isMeta=True),
            'typed text that begins like a command row': dict(
                shapes.typed_human(), promptSource='typed', message=dict(role='user', content=COMMAND_NAME)),
            'custom command': command_row('<command-message>review</command-message>\n'
                                          '<command-name>/review</command-name>'),
            'shell input': command_row('<bash-input>true</bash-input>'),
            'shell output': command_row('<bash-stdout></bash-stdout><bash-stderr></bash-stderr>'),
            'interrupt': interrupt(),
        }

    def local_command_rows(self):
        return {
            'command name': command_row(COMMAND_NAME),
            'command output': command_row(COMMAND_OUTPUT),
            'command name without a prompt ID': {key: value for key, value in command_row(COMMAND_NAME).items()
                                                 if key != 'promptId'},
        }

    def rows_that_are_not_inputs(self):
        return {
            'tool result': dict(type='user', sessionId=SESSION, isSidechain=False, message=dict(
                role='user', content=[dict(type='tool_result', tool_use_id='call', content='result')])),
            'skill body': command_row('Base directory for this skill: /skills/example', isMeta=True),
            'stop hook feedback': command_row('Stop hook feedback:\n- continue', isMeta=True),
            'command caveat': command_row('<local-command-caveat>Caveat</local-command-caveat>', isMeta=True),
            'answer': answer('Answer.'),
            'system command row': dict(type='system', subtype='local_command', sessionId=SESSION,
                                       isSidechain=False, content=COMMAND_NAME),
            **self.local_command_rows(),
            **self.other_attachments(),
        }

    def test_input_id_line_row_is_the_prompt_hook_message_that_carries_the_line(self):
        self.assertEqual(adapter.input_id_line('gaid-1'), 'ghost-alice-input-id: gaid-1')
        row = id_line_row('gaid-1', uuid='line', parent='prompt')
        among_lines = id_line_row('gaid-1', uuid='line', parent='prompt', before=['Notice.'], after=['More.'])
        self.assertTrue(adapter.has_input_id_line(row, 'gaid-1'))
        self.assertTrue(adapter.has_input_id_line(among_lines, 'gaid-1'))
        self.assertFalse(adapter.has_input_id_line(row, 'gaid-2'))
        self.assertFalse(adapter.has_input_id_line(row, 'gaid'))
        changes = {
            'another hook event': dict(hookEvent='Stop'),
            'another attachment type': dict(type='hook_additional_context'),
            'content that is not text': dict(content=['ghost-alice-input-id: gaid-1']),
            'line inside a longer line': dict(content='see ghost-alice-input-id: gaid-1'),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                self.assertFalse(adapter.has_input_id_line(dict(row, attachment=dict(row['attachment'], **change)),
                                                           'gaid-1'))
        for name, other in {'user row': shapes.typed_human('ghost-alice-input-id: gaid-1'),
                            'row of another type with the attachment': dict(row, type='user'),
                            'row without an attachment': dict(type='attachment')}.items():
            with self.subTest(row=name):
                self.assertFalse(adapter.has_input_id_line(other, 'gaid-1'))

    def test_content_user_attachment_needs_only_a_queued_prompt_outside_a_sidechain(self):
        for name, row in self.prompt_attachments().items():
            with self.subTest(row=name):
                self.assertTrue(adapter.is_content_user_attachment(row))
        user_row_with_attachment = dict(shapes.typed_human(), attachment=shapes.queued_human()['attachment'])
        for name, row in {**self.other_attachments(), 'user row': shapes.typed_human(),
                          'user row with a queued attachment': user_row_with_attachment}.items():
            with self.subTest(row=name):
                self.assertFalse(adapter.is_content_user_attachment(row))

    def test_native_records_keep_queued_prompt_content_even_when_the_sender_is_unknown(self):
        for name, row in self.prompt_attachments().items():
            with self.subTest(row=name):
                prompt = row['attachment']['prompt']
                blocks = [text(prompt)] if isinstance(prompt, str) else prompt
                self.assertEqual(adapter.native_records_from_rows({7: row}), {7: message('user', *blocks)})
        for name, row in self.other_attachments().items():
            with self.subTest(row=name):
                self.assertEqual(adapter.native_records_from_rows({7: row}), {})

    def test_input_rows_are_prompt_rows_and_queued_prompts_whoever_sent_them(self):
        for name, row in {**self.prompt_user_rows(), **self.prompt_attachments()}.items():
            with self.subTest(row=name):
                self.assertTrue(adapter.is_input_row(row))
        for name, row in self.rows_that_are_not_inputs().items():
            with self.subTest(row=name):
                self.assertFalse(adapter.is_input_row(row))

    def test_local_command_row_is_a_built_in_command_row_the_host_wrote_without_a_prompt_source(self):
        for name, row in self.local_command_rows().items():
            with self.subTest(row=name):
                self.assertTrue(adapter.is_local_command_row(row))
        others = {**self.prompt_user_rows(), **self.prompt_attachments(), **self.rows_that_are_not_inputs(),
                  'command name in a block list': command_row([text(COMMAND_NAME)]),
                  'command name on a row of another type': dict(command_row(COMMAND_NAME), type='system')}
        for name in self.local_command_rows():
            del others[name]
        for name, row in others.items():
            with self.subTest(row=name):
                self.assertFalse(adapter.is_local_command_row(row))

    def test_interrupt_row_is_the_single_text_block_the_host_wrote_without_a_prompt_source(self):
        tool_use = '[Request interrupted by user for tool use]'
        for row in (interrupt(), interrupt(tool_use)):
            with self.subTest(text=row['message']['content'][0]['text']):
                self.assertTrue(adapter.is_interrupt_row(row))
                self.assertTrue(adapter.is_input_row(row))
        others = {
            'same text the user typed': interrupt(promptSource='typed'),
            'same text as a string': command_row('[Request interrupted by user]'),
            'two blocks': dict(interrupt(), message=dict(role='user', content=[text(tool_use), text('more')])),
            'another text': interrupt('[Request interrupted]'),
            'block of another type': dict(interrupt(), message=dict(role='user', content=[
                dict(type='tool_result', text='[Request interrupted by user]')])),
            'answer': answer('[Request interrupted by user]'),
            'command name': command_row(COMMAND_NAME),
        }
        for name, row in others.items():
            with self.subTest(row=name):
                self.assertFalse(adapter.is_interrupt_row(row))

    def test_row_markers_are_read_as_the_host_wrote_them(self):
        row = shapes.typed_human()
        self.assertTrue(adapter.owns_row(row, SESSION))
        self.assertFalse(adapter.owns_row(row, 'another-session'))
        self.assertFalse(adapter.owns_row(dict(row, isSidechain=True), SESSION))
        self.assertTrue(adapter.prompt_id_matches(row, dict(native_prompt_id='typed')))
        self.assertTrue(adapter.prompt_id_matches(shapes.queued_human(), dict(native_prompt_id='typed')))
        self.assertFalse(adapter.prompt_id_matches(row, dict(native_prompt_id='other')))
        self.assertFalse(adapter.prompt_id_matches(row, {}))
        self.assertTrue(adapter.is_transcript_only(compact_summary('Summary.')))
        self.assertFalse(adapter.is_transcript_only(dict(row, isVisibleInTranscriptOnly='true')))
        self.assertFalse(adapter.is_transcript_only(row))
        self.assertTrue(adapter.is_queued_user_row(dict(row, promptSource='queued')))
        self.assertFalse(adapter.is_queued_user_row(row))
        self.assertFalse(adapter.is_queued_user_row(dict(shapes.queued_human(), promptSource='queued')))

    def test_row_link_key_is_the_nonempty_uuid_of_any_row(self):
        for row in (shapes.typed_human(), answer('Answer.'), shapes.queued_human(), command_row(COMMAND_NAME)):
            with self.subTest(type=row['type']):
                self.assertEqual(adapter.row_link_key(dict(row, uuid='row-uuid')), 'row-uuid')
        for name, row in {'no uuid': shapes.typed_human(), 'empty uuid': dict(shapes.typed_human(), uuid=''),
                          'uuid that is not text': dict(shapes.typed_human(), uuid=5)}.items():
            with self.subTest(row=name):
                self.assertIsNone(adapter.row_link_key(row))

    def test_prompt_texts_lists_every_text_form_a_staged_input_can_equal(self):
        blocks = dict(shapes.typed_human(), message=dict(role='user', content=[text('first'), text('second')]))
        self.assertEqual(adapter.prompt_texts(blocks), ['firstsecond', 'first\nsecond', 'first', 'second'])
        self.assertEqual(adapter.prompt_texts(shapes.desktop_sdk('Brief.')), ['Brief.'])
        self.assertEqual(adapter.prompt_texts(shapes.queued_human('Queued.')), ['Queued.'])
        self.assertEqual(adapter.prompt_texts(shapes.queued_human_with_image('Seen.')), ['Seen.'] * 3)
        self.assertEqual(adapter.prompt_texts(command_row('Skill body.', isMeta=True)), ['Skill body.'])
        for name, row in {'answer': answer('Answer.'), 'system row': dict(type='system', content='Text.'),
                          'hook message': id_line_row('gaid-1', uuid='line', parent='prompt'),
                          'image only': dict(shapes.typed_human(), message=dict(role='user', content=[self.IMAGE]))}.items():
            with self.subTest(row=name):
                self.assertEqual(adapter.prompt_texts(row), [])


class TranscriptFileCase(unittest.TestCase):
    """A transcript file in a temporary folder and a boundary captured before the rows under test."""

    PARENT = 'earlier-answer-0'

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name).resolve() / (SESSION + '.jsonl')

    def transcript(self, appended, *, turns=1, boundary=None):
        """Write earlier turns and the appended rows; return the bytes and the boundary between them."""
        before = transcript_bytes(earlier_turns(turns))
        self.path.write_bytes(before)
        captured = (native_transcript.capture_append_boundary(str(self.path)) if boundary is None
                    else boundary(self.path, before, len(before)))
        added = transcript_bytes(appended)
        with self.path.open('ab') as stream:
            stream.write(added)
        return before + added, captured

    def prompt(self, content='Current request.', uuid='prompt'):
        return linked(shapes.typed_human(content), uuid, self.PARENT)


class TranscriptSnapshotTests(TranscriptFileCase):
    def test_prefix_boundary_matches_the_captured_prefix_without_file_identity(self):
        raw = b'{"type":"user"}\n'
        boundary = prefix_boundary('/tmp/transcript.jsonl', raw, len(raw))
        snapshot = adapter.TranscriptSnapshot(raw + b'next row\n')
        self.assertTrue(snapshot.matches_boundary(boundary))
        self.assertTrue(snapshot.matches_boundary(dict(boundary, device=1, inode=2)))
        self.assertTrue(snapshot.matches_boundary({key: boundary[key] for key in ('path', 'offset', 'prefix_digest')}))
        for changed in (dict(boundary, offset=True), dict(boundary, offset=len(raw) + 100),
                        dict(boundary, prefix_digest='changed')):
            with self.subTest(boundary=changed):
                self.assertFalse(snapshot.matches_boundary(changed))
        for missing in ('offset', 'prefix_digest'):
            with self.subTest(missing=missing):
                self.assertFalse(snapshot.matches_boundary({k: v for k, v in boundary.items() if k != missing}))
        self.assertFalse(snapshot.matches_boundary(None))
        self.assertIsNone(snapshot.prefix_digest(True))
        self.assertFalse(adapter.TranscriptSnapshot(raw[:-1]).matches_boundary(boundary))
        self.assertFalse(adapter.TranscriptSnapshot(b'X' + raw[1:]).matches_boundary(boundary))
        self.assertTrue(adapter.TranscriptSnapshot(b'first\n').matches_boundary(
            prefix_boundary('/tmp/new.jsonl', b'', 0)))

    def test_prefix_boundary_needs_a_read_from_the_first_byte(self):
        content, boundary = self.transcript([self.prompt()], turns=12)
        captured_prefix = prefix_boundary(self.path, content, boundary['offset'])
        whole = adapter.TranscriptSnapshot.read(str(self.path), captured_prefix)
        self.assertEqual(whole.base, 0)
        self.assertTrue(whole.matches_boundary(captured_prefix))
        partial = adapter.TranscriptSnapshot.read(str(self.path), boundary)
        self.assertGreater(partial.base, 0)
        self.assertFalse(partial.matches_boundary(captured_prefix))

    def test_tail_boundary_matches_while_the_bytes_before_it_stay(self):
        content, boundary = self.transcript([self.prompt()], turns=12)
        offset = boundary['offset']
        self.assertEqual(boundary['tail_length'], 4096)
        partial = adapter.TranscriptSnapshot.read(str(self.path), boundary)
        whole = adapter.TranscriptSnapshot.read(str(self.path))
        self.assertEqual((partial.base, partial.raw, partial.path), (offset - 4096, content[offset - 4096:], str(self.path)))
        self.assertEqual((whole.base, whole.raw), (0, content))
        self.path.write_bytes(content + transcript_bytes([answer('Appended later.')]))
        for snapshot in (partial, whole, adapter.TranscriptSnapshot.read(str(self.path), boundary),
                         adapter.TranscriptSnapshot.read(str(self.path))):
            self.assertTrue(snapshot.matches_boundary(boundary))
        for name, changed in {'position that is not a number': dict(boundary, offset=True),
                              'length that is not a number': dict(boundary, tail_length='4096'),
                              'no length': {k: v for k, v in boundary.items() if k != 'tail_length'},
                              'no bytes compared before the position': dict(
                                  boundary, tail_length=0, tail_digest=source_reference.text_digest(b'')),
                              'position beyond the read': dict(boundary, offset=len(content) + 1)}.items():
            with self.subTest(boundary=name):
                self.assertFalse(whole.matches_boundary(changed))
                self.assertFalse(partial.matches_boundary(changed))
        newline_first = adapter.TranscriptSnapshot(b'\n' + content)
        after_one_byte = dict(offset=1, **native_transcript.cursor_tail(b'\n'))
        self.assertTrue(newline_first.matches_boundary(after_one_byte))
        for field in ('offset', 'tail_length'):
            with self.subTest(true_in_place_of_one=field):
                self.assertFalse(newline_first.matches_boundary(dict(after_one_byte, **{field: True})))
        changed_files = {
            'other bytes before the position': b'X' * offset + content[offset:],
            'one changed byte before the position': content[:offset - 2] + b'X' + content[offset - 1:],
            'cut before the position': content[:offset - 10],
        }
        for name, changed in changed_files.items():
            with self.subTest(file=name):
                self.path.write_bytes(changed)
                self.assertIsNone(adapter.TranscriptSnapshot.read(str(self.path), boundary))
                self.assertFalse(adapter.TranscriptSnapshot.read(str(self.path)).matches_boundary(boundary))

    def test_boundary_captured_before_the_file_existed_matches_its_first_rows(self):
        boundary = native_transcript.capture_append_boundary(str(self.path))
        self.assertEqual(boundary, tail_boundary(self.path, b'', 0))
        self.assertIsNone(adapter.TranscriptSnapshot.read(str(self.path), boundary))
        self.assertIsNone(adapter.TranscriptSnapshot.read(str(self.path)))
        self.path.write_bytes(b'{"first":1}\n')
        snapshot = adapter.TranscriptSnapshot.read(str(self.path), boundary)
        self.assertEqual(snapshot.base, 0)
        self.assertTrue(snapshot.matches_boundary(boundary))

    def test_read_returns_none_for_a_malformed_tail_boundary_and_passes_other_read_errors_on(self):
        _, boundary = self.transcript([], turns=12)
        malformed = {'no position': dict(path=str(self.path), tail_length=1, tail_digest='x'),
                     'position as text': dict(boundary, offset='10'), 'not a dict': 5}
        for name, value in malformed.items():
            with self.subTest(boundary=name):
                self.assertIsNone(adapter.TranscriptSnapshot.read(str(self.path), value))
        for name, path in {'no path': None, 'path with a null character': str(self.path) + '\0'}.items():
            with self.subTest(path=name):
                self.assertIsNone(adapter.TranscriptSnapshot.read(path))
        with mock.patch.object(Path, 'open', side_effect=PermissionError('denied')):
            for arguments in ((str(self.path),), (str(self.path), boundary)):
                with self.subTest(arguments=len(arguments)), self.assertRaises(PermissionError):
                    adapter.TranscriptSnapshot.read(*arguments)

    def test_partial_read_digests_the_file_from_its_first_byte(self):
        row = linked(shapes.desktop_sdk('Brief.'), 'brief', self.PARENT)
        content, boundary = self.transcript([row], turns=12)
        snapshot = adapter.TranscriptSnapshot.read(str(self.path), boundary)
        self.assertGreater(snapshot.base, 0)
        for end in (snapshot.base, boundary['offset'], len(content)):
            with self.subTest(end=end):
                self.assertEqual(snapshot.prefix_digest(end), hashlib.sha256(content[:end]).hexdigest())
        for outside in (snapshot.base - 1, len(content) + 1, True):
            with self.subTest(outside=outside):
                self.assertIsNone(snapshot.prefix_digest(outside))
        with mock.patch.object(Path, 'open', side_effect=PermissionError('denied')):
            with self.assertRaises(PermissionError):
                snapshot.prefix_digest(len(content))
        start = span(content, row)[0]
        self.path.write_bytes(content[:start] + b'X' + content[start + 1:])
        self.assertIsNone(snapshot.prefix_digest(len(content)))
        self.assertEqual(snapshot.prefix_digest(start), hashlib.sha256(content[:start]).hexdigest())
        self.path.write_bytes(content[:snapshot.base - 1])
        self.assertIsNone(snapshot.prefix_digest(len(content)))
        self.path.unlink()
        self.assertIsNone(snapshot.prefix_digest(len(content)))

    def test_partial_read_reports_rows_at_their_positions_in_the_file(self):
        prompt, line = self.prompt(), id_line_row('gaid-1', uuid='line', parent='prompt')
        content, boundary = self.transcript([prompt, line], turns=12)
        self.path.write_bytes(content + b'not json\n' + transcript_bytes([
            answer('No uuid.'), dict(answer('Uuid that is not text.'), uuid=5)]))
        offset = boundary['offset']
        partial = adapter.TranscriptSnapshot.read(str(self.path), boundary)
        whole = adapter.TranscriptSnapshot.read(str(self.path))
        self.assertGreater(partial.base, 0)
        key = (len('Current request.'), source_reference.text_digest('Current request.'))
        for snapshot in (partial, whole):
            with self.subTest(base=snapshot.base):
                self.assertEqual(snapshot.rows_with(*key, offset), [span(content, prompt)])
                self.assertEqual(snapshot.rows_with(*key, span(content, prompt)[1]), [])
                rows = snapshot.rows_by_uuid(offset)
                self.assertEqual(rows, {'prompt': (*span(content, prompt), prompt), 'line': (*span(content, line), line)})
                self.assertIs(snapshot.rows_by_uuid(offset), rows)
                self.assertEqual(list(snapshot.rows_by_uuid(span(content, line)[0])), ['line'])


class TranscriptCacheTests(TranscriptFileCase):
    def test_one_read_serves_every_boundary_it_covers(self):
        content, boundary = self.transcript([self.prompt()], turns=12)
        later = tail_boundary(self.path, content, len(content))
        near_the_start = tail_boundary(self.path, content, len(transcript_bytes(earlier_turns(1))))
        cache = adapter.TranscriptCache()
        with mock.patch.object(native_transcript, 'read_appended', wraps=native_transcript.read_appended) as read:
            partial = cache.snapshot(str(self.path), boundary)
            self.assertGreater(partial.base, 0)
            self.assertIs(cache.snapshot(str(self.path), later), partial)
            self.assertEqual(read.call_count, 1)
            whole = cache.snapshot(str(self.path), near_the_start)
            self.assertEqual((whole.base, read.call_count), (0, 2))
            for covered in (boundary, later, prefix_boundary(self.path, content, boundary['offset'])):
                self.assertIs(cache.snapshot(str(self.path), covered), whole)
            self.assertEqual(read.call_count, 2)

    def test_prefix_boundary_replaces_a_partial_read(self):
        content, boundary = self.transcript([self.prompt()], turns=12)
        cache = adapter.TranscriptCache()
        partial = cache.snapshot(str(self.path), boundary)
        whole = cache.snapshot(str(self.path), prefix_boundary(self.path, content, boundary['offset']))
        self.assertGreater(partial.base, 0)
        self.assertEqual(whole.base, 0)
        self.assertIs(cache.snapshot(str(self.path), boundary), whole)

    def test_a_refused_read_leaves_the_kept_read(self):
        content, boundary = self.transcript([self.prompt()], turns=12)
        near_the_start = tail_boundary(self.path, content, len(transcript_bytes(earlier_turns(1))))
        cache = adapter.TranscriptCache()
        partial = cache.snapshot(str(self.path), boundary)
        self.assertGreater(partial.base, 0)
        self.assertIsNone(cache.snapshot(str(self.path), dict(near_the_start, tail_digest='other bytes')))
        with mock.patch.object(native_transcript, 'read_appended', wraps=native_transcript.read_appended) as read:
            self.assertIs(cache.snapshot(str(self.path), boundary), partial)
        self.assertEqual(read.call_count, 0)

    def test_a_failed_read_is_not_kept(self):
        boundary = tail_boundary(self.path, b'', 0)
        cache = adapter.TranscriptCache()
        self.assertIsNone(cache.snapshot(str(self.path), boundary))
        self.path.write_bytes(b'{"first":1}\n')
        with mock.patch.object(Path, 'open', side_effect=PermissionError('denied')):
            with self.assertRaises(PermissionError):
                cache.snapshot(str(self.path), boundary)
        self.assertEqual(cache.snapshot(str(self.path), boundary).raw, b'{"first":1}\n')


class LocateStagedInputTests(TranscriptFileCase):
    TEXT = 'Current request.'

    def locate(self, observed, cursors=None, **options):
        return adapter.locate_staged_input(observed, SESSION, cursors or {}, **options)

    def staged(self, boundary, content=TEXT, input_event_id='gaid-1'):
        """The observation of an input that was staged with Ghost-ALICE's ID of the input."""
        return observation(content, boundary, input_event_id=input_event_id)

    def located(self, content, row, *, actor='human', input_text=TEXT):
        start, end = span(content, row)
        return dict(status='located', actor=actor, cursor_key=str(self.path), start_offset=start, end_offset=end,
                    link_key=row['uuid'], input_text=input_text)

    def not_found(self):
        return dict(status='row-not-found', cursor_key=str(self.path))

    def test_input_id_line_row_leads_to_the_user_row_of_its_input(self):
        prompt = self.prompt()
        content, boundary = self.transcript([prompt, id_line_row('gaid-1', uuid='line', parent='prompt')])
        self.assertEqual(self.locate(self.staged(boundary)), self.located(content, prompt))

    def test_input_id_line_among_other_lines_of_the_message_is_found(self):
        prompt = self.prompt()
        line = id_line_row('gaid-1', uuid='line', parent='prompt', before=['Notice for the user.'], after=['More.'])
        content, boundary = self.transcript([prompt, line])
        self.assertEqual(self.locate(self.staged(boundary)), self.located(content, prompt))

    def test_input_id_line_row_under_a_queued_attachment_locates_the_attachment(self):
        queued = linked(shapes.queued_human(self.TEXT), 'queued', self.PARENT)
        content, boundary = self.transcript([queued, id_line_row('gaid-1', uuid='line', parent='queued')])
        self.assertEqual(self.locate(self.staged(boundary)), self.located(content, queued))

    def test_climb_passes_every_row_that_is_not_prompt_shaped(self):
        prompt = self.prompt()
        between = [
            id_line_row('gaid-9', uuid='another-hook', parent='prompt'),
            linked(command_row('Base directory for this skill: /skills/example', isMeta=True), 'skill', 'another-hook'),
            linked(answer('Working.'), 'working', 'skill'),
            linked(dict(shapes.typed_human(self.TEXT), sessionId='another-session'), 'another-session', 'working'),
            linked(dict(shapes.typed_human(self.TEXT), isSidechain=True), 'sidechain', 'another-session'),
            linked(command_row('<local-command-caveat>Caveat</local-command-caveat>', isMeta=True), 'caveat', 'sidechain'),
            linked(command_row(COMMAND_NAME), 'command', 'caveat'),
            linked(command_row(COMMAND_OUTPUT), 'output', 'command'),
            linked(compact_summary(self.TEXT), 'summary', 'output'),
        ]
        rows = [prompt, *between, id_line_row('gaid-1', uuid='line', parent='summary')]
        content, boundary = self.transcript(rows)
        self.assertEqual(self.locate(self.staged(boundary)), self.located(content, prompt))

    def test_line_that_reaches_no_row_of_its_input_locates_nothing(self):
        line = id_line_row('gaid-1', uuid='line', parent='prompt')
        cases = {
            'no parent': [id_line_row('gaid-1', uuid='line', parent=None)],
            'parent before the boundary': [id_line_row('gaid-1', uuid='line', parent='earlier-0')],
            'parents in a cycle': [linked(answer('One.'), 'one', 'two'), linked(answer('Two.'), 'two', 'one'),
                                   id_line_row('gaid-1', uuid='line', parent='two')],
            'row with another text': [self.prompt('Another request.'), line],
            'line of another input': [self.prompt(), id_line_row('gaid-2', uuid='line', parent='prompt')],
            'no line': [self.prompt()],
        }
        for name, rows in cases.items():
            with self.subTest(rows=name):
                _, boundary = self.transcript(rows)
                self.assertEqual(self.locate(self.staged(boundary)), self.not_found())

    def test_first_prompt_shaped_row_above_the_line_decides_and_no_row_above_it_is_tried(self):
        cases = {
            'interrupt row': (linked(interrupt(), 'first-above', 'prompt'), None),
            'prompt with another text': (linked(shapes.typed_human('Another request.'), 'first-above', 'prompt'), None),
            'row of another input': (linked(shapes.typed_human(self.TEXT), 'first-above', 'prompt'), {'first-above'}),
        }
        for name, (first_above, taken) in cases.items():
            with self.subTest(row=name):
                rows = [self.prompt(), first_above, id_line_row('gaid-1', uuid='line', parent='first-above')]
                _, boundary = self.transcript(rows)
                self.assertEqual(self.locate(self.staged(boundary), taken=taken), self.not_found())

    def test_interrupt_row_is_never_the_row_of_an_input(self):
        content_text = '[Request interrupted by user]'
        line = id_line_row('gaid-1', uuid='line', parent='row')
        _, boundary = self.transcript([linked(interrupt(), 'row', self.PARENT), line])
        self.assertEqual(self.locate(self.staged(boundary, content_text)), self.not_found())
        typed = linked(dict(shapes.typed_human(content_text), promptSource='typed'), 'row', self.PARENT)
        content, boundary = self.transcript([typed, line])
        self.assertEqual(self.locate(self.staged(boundary, content_text)),
                         self.located(content, typed, input_text=content_text))

    def test_lines_that_reach_two_rows_are_ambiguous_and_two_lines_on_one_row_are_not(self):
        first, second = self.prompt(uuid='first'), linked(shapes.typed_human(self.TEXT), 'second', 'first')
        rows = [first, id_line_row('gaid-1', uuid='line-1', parent='first'),
                second, id_line_row('gaid-1', uuid='line-2', parent='second')]
        content, boundary = self.transcript(rows)
        self.assertEqual(self.locate(self.staged(boundary)), dict(status='row-ambiguous', cursor_key=str(self.path)))
        self.assertEqual(self.locate(self.staged(boundary), taken={'first'}), self.located(content, second))
        rows = [first, id_line_row('gaid-1', uuid='line-1', parent='first'),
                id_line_row('gaid-1', uuid='line-2', parent='line-1')]
        content, boundary = self.transcript(rows)
        self.assertEqual(self.locate(self.staged(boundary)), self.located(content, first))
        self.assertEqual(self.locate(self.staged(boundary), taken={'first'}), self.not_found())

    def test_search_starts_at_the_later_of_the_boundary_and_the_stored_position(self):
        prompt = self.prompt()
        content, boundary = self.transcript([prompt, id_line_row('gaid-1', uuid='line', parent='prompt')])
        observed = self.staged(boundary)
        self.assertEqual(self.locate(observed, {str(self.path): 1}), self.located(content, prompt))
        self.assertEqual(self.locate(observed, {str(self.path): span(content, prompt)[1]}), self.not_found())
        for name, position in {'beyond the file': len(content) + 1, 'not a number': 'ten'}.items():
            with self.subTest(position=name):
                self.assertEqual(self.locate(observed, {str(self.path): position}),
                                 dict(status='transcript-unavailable'))

    def test_input_without_an_input_id_is_located_by_the_host_prompt_id(self):
        prompt = self.prompt()
        content, boundary = self.transcript([prompt], boundary=prefix_boundary)
        observed = observation(self.TEXT, boundary, native_prompt_id='typed')
        self.assertEqual(self.locate(observed), self.located(content, prompt))
        self.assertEqual(self.locate(observed, taken={'prompt'}), self.not_found())
        self.assertEqual(self.locate(observation(self.TEXT, boundary, native_prompt_id='other')), self.not_found())
        self.assertEqual(self.locate(observation(self.TEXT, boundary)), self.not_found())
        content, boundary = self.transcript([prompt, linked(shapes.typed_human(self.TEXT), 'second', 'prompt')],
                                            boundary=prefix_boundary)
        self.assertEqual(self.locate(observation(self.TEXT, boundary, native_prompt_id='typed')),
                         dict(status='row-ambiguous', cursor_key=str(self.path)))

    def test_legacy_input_cannot_take_a_prompt_identified_by_a_new_hook(self):
        newer = self.prompt()
        between = linked(answer('Between.'), 'between', 'prompt')
        line = id_line_row('gaid-1', uuid='line', parent='between', before=['Notice'])
        for older in (None, self.prompt(uuid='older')):
            with self.subTest(two_prompts=older is not None):
                rows = ([older] if older else []) + [newer, between, line]
                content, boundary = self.transcript(rows, turns=0, boundary=prefix_boundary)
                legacy = observation(self.TEXT, boundary, native_prompt_id='typed')
                cache = adapter.TranscriptCache()
                first = self.locate(legacy, cache=cache)
                self.assertEqual(first, self.located(content, older) if older else self.not_found())
                taken = {first['link_key']} if older else set()
                modern = self.staged(tail_boundary(self.path, content, 0))
                self.assertEqual(self.locate(modern, cache=cache, taken=taken), self.located(content, newer))

    def test_empty_uuid_cannot_link_a_hook_to_a_legacy_prompt(self):
        prompt = self.prompt(uuid='')
        line = id_line_row('gaid-1', uuid='line', parent='')
        content, boundary = self.transcript([prompt, line], turns=0)
        legacy = observation(self.TEXT, prefix_boundary(self.path, content, 0), native_prompt_id='typed')
        located = self.locate(legacy)
        self.assertEqual(located['status'], 'located')
        self.assertIsNone(located['link_key'])
        self.assertEqual(located['start_offset'], 0)
        self.assertEqual(self.locate(self.staged(boundary)), self.not_found())

    def test_only_an_owned_prompt_hook_with_an_input_id_can_reserve_a_prompt(self):
        prompt = self.prompt()
        line = id_line_row('gaid-1', uuid='line', parent='prompt')
        for other in (dict(line, sessionId='other'), dict(line, isSidechain=True),
                      dict(line, attachment=dict(line['attachment'], hookEvent='Stop')),
                      id_line_row('', uuid='line', parent='prompt')):
            with self.subTest(other=other):
                content, boundary = self.transcript([prompt, other], boundary=prefix_boundary)
                legacy = observation(self.TEXT, boundary, native_prompt_id='typed')
                self.assertEqual(self.locate(legacy), self.located(content, prompt))
                self.assertEqual(self.locate(self.staged(boundary)), self.not_found())

    def test_a_row_at_a_taken_position_belongs_to_another_input(self):
        row = shapes.typed_human(self.TEXT)
        self.assertNotIn('uuid', row)
        content, boundary = self.transcript([row], boundary=prefix_boundary)
        observed = observation(self.TEXT, boundary, native_prompt_id='typed')
        start, end = span(content, row)
        found = dict(status='located', actor='human', cursor_key=str(self.path), start_offset=start, end_offset=end,
                     link_key=None, input_text=self.TEXT)
        self.assertEqual(self.locate(observed), found)
        self.assertEqual(self.locate(observed, taken={(str(self.path), start)}), self.not_found())
        for name, taken in {'end of the row': {(str(self.path), end)}, 'row of another file': {('/other.jsonl', start)},
                            'uuid of another row': {'other'}, 'no row': set()}.items():
            with self.subTest(taken=name):
                self.assertEqual(self.locate(observed, taken=taken), found)
        earlier, prompt = self.prompt('An earlier request.', uuid='earlier'), self.prompt()
        content, boundary = self.transcript([earlier, prompt, id_line_row('gaid-1', uuid='line', parent='prompt')])
        for row, expected in ((prompt, self.not_found()), (earlier, self.located(content, prompt))):
            with self.subTest(taken=row['uuid']):
                start, _ = span(content, row)
                self.assertEqual(self.locate(self.staged(boundary), taken={(str(self.path), start)}), expected)

    def test_text_alone_never_locates_a_row(self):
        without_prompt_id = {key: value for key, value in shapes.typed_human(self.TEXT).items() if key != 'promptId'}
        rows = [linked(without_prompt_id, 'no-prompt-id', self.PARENT),
                linked(compact_summary(self.TEXT, promptId='typed'), 'summary', 'no-prompt-id'),
                linked(shapes.queued_human(self.TEXT), 'queued', 'summary')]
        _, boundary = self.transcript(rows, boundary=prefix_boundary)
        for observed in (observation(self.TEXT, boundary, native_prompt_id='typed'), observation(self.TEXT, boundary)):
            self.assertEqual(self.locate(observed), self.not_found())

    def test_resolve_returns_the_locator_of_a_known_actor_and_of_an_unknown_one_only_when_allowed(self):
        retry = linked(shapes.queued(dict(type='queued_command', commandMode='prompt', prompt=self.TEXT,
                                          rowSource='local')), 'retry', self.PARENT)
        content, boundary = self.transcript([retry, id_line_row('gaid-1', uuid='line', parent='retry')])
        observed, located = self.staged(boundary), self.located(content, retry, actor=None)
        locator = {key: value for key, value in located.items() if key not in ('status', 'input_text')}
        self.assertEqual(self.locate(observed), located)
        self.assertIsNone(adapter.resolve_staged_input(observed, SESSION, {}))
        self.assertEqual(adapter.resolve_staged_input(observed, SESSION, {}, allow_unknown=True), locator)
        prompt = self.prompt()
        content, boundary = self.transcript([prompt, id_line_row('gaid-1', uuid='line', parent='prompt')])
        start, end = span(content, prompt)
        self.assertEqual(adapter.resolve_staged_input(self.staged(boundary), SESSION, {}),
                         dict(actor='human', cursor_key=str(self.path), start_offset=start, end_offset=end,
                              link_key='prompt'))
        self.assertIsNone(adapter.resolve_staged_input(self.staged(boundary, 'Another request.'), SESSION, {}))
        cache = adapter.TranscriptCache()
        with mock.patch.object(native_transcript, 'read_appended', wraps=native_transcript.read_appended) as read:
            for _ in range(2):
                self.assertIsNotNone(adapter.resolve_staged_input(self.staged(boundary), SESSION, {}, cache=cache))
        self.assertEqual(read.call_count, 1)

    def test_unusable_boundary_or_file_makes_the_transcript_unavailable(self):
        content, boundary = self.transcript([self.prompt(), id_line_row('gaid-1', uuid='line', parent='prompt')])
        cases = {
            'no boundary': None,
            'path that is not text': dict(boundary, path=5),
            'file that does not exist': dict(boundary, path=str(self.path.with_name('missing.jsonl'))),
            'other bytes before the position': dict(boundary, tail_digest=source_reference.text_digest(b'other')),
            'position beyond the file': tail_boundary(self.path, content + b'x\n', len(content) + 2),
            'boundary without its position': {key: value for key, value in boundary.items() if key != 'offset'},
            'prefix that the file no longer has': dict(prefix_boundary(self.path, content, boundary['offset']),
                                                       prefix_digest='0' * 64),
        }
        for name, changed in cases.items():
            with self.subTest(boundary=name):
                self.assertEqual(self.locate(self.staged(changed)), dict(status='transcript-unavailable'))
                self.assertIsNone(adapter.resolve_staged_input(self.staged(changed), SESSION, {}))

    def test_partial_read_locates_the_same_row_as_a_read_from_the_first_byte(self):
        prompt = self.prompt()
        content, boundary = self.transcript([prompt, id_line_row('gaid-1', uuid='line', parent='prompt')], turns=12)
        partial, whole = adapter.TranscriptCache(), adapter.TranscriptCache()
        whole.snapshot(str(self.path), tail_boundary(self.path, content, 0))
        results = [self.locate(self.staged(boundary), cache=cache) for cache in (partial, whole)]
        self.assertGreater(boundary['offset'] - boundary['tail_length'], 0)
        self.assertEqual(partial.snapshot(str(self.path), boundary).base, boundary['offset'] - boundary['tail_length'])
        self.assertEqual(whole.snapshot(str(self.path), boundary).base, 0)
        self.assertEqual(results, [self.located(content, prompt)] * 2)

    def test_one_cache_reads_the_file_once_for_two_inputs(self):
        first = self.prompt('First request.', 'first')
        second = linked(shapes.typed_human('Second request.'), 'second', 'first')
        rows = [first, id_line_row('gaid-1', uuid='line-1', parent='first'),
                second, id_line_row('gaid-2', uuid='line-2', parent='second')]
        content, boundary = self.transcript(rows, turns=12)
        later = tail_boundary(self.path, content, span(content, second)[0])
        cache = adapter.TranscriptCache()
        with mock.patch.object(native_transcript, 'read_appended', wraps=native_transcript.read_appended) as read:
            results = [self.locate(self.staged(boundary, 'First request.'), cache=cache),
                       self.locate(self.staged(later, 'Second request.', 'gaid-2'), cache=cache)]
        self.assertEqual(results, [self.located(content, first, input_text='First request.'),
                                   self.located(content, second, input_text='Second request.')])
        self.assertEqual(read.call_count, 1)

    def test_boundary_of_a_replaced_file_is_unavailable_and_the_next_boundary_reads_again(self):
        replaced = transcript_bytes([linked(shapes.typed_human('Request in the replaced file.'), 'replaced')])
        stale = tail_boundary(self.path, replaced, len(replaced))
        prompt = self.prompt()
        content, boundary = self.transcript([prompt, id_line_row('gaid-2', uuid='line', parent='prompt')])
        cache = adapter.TranscriptCache()
        with mock.patch.object(native_transcript, 'read_appended', wraps=native_transcript.read_appended) as read:
            results = [self.locate(self.staged(stale), cache=cache),
                       self.locate(self.staged(boundary, input_event_id='gaid-2'), cache=cache)]
        self.assertEqual(results, [dict(status='transcript-unavailable'), self.located(content, prompt)])
        self.assertEqual(read.call_count, 2)

    def test_kept_read_does_not_vouch_for_a_boundary_recorded_from_other_bytes(self):
        prompt = self.prompt()
        content, boundary = self.transcript([prompt, id_line_row('gaid-1', uuid='line', parent='prompt')], turns=12)
        from_other_bytes = dict(boundary, tail_digest=source_reference.text_digest(b'x' * boundary['tail_length']))
        without_bytes = dict(boundary, tail_length=0, tail_digest=source_reference.text_digest(b''))
        cache = adapter.TranscriptCache()
        with mock.patch.object(native_transcript, 'read_appended', wraps=native_transcript.read_appended) as read:
            self.assertEqual(self.locate(self.staged(boundary), cache=cache), self.located(content, prompt))
            for name, changed in {'other bytes': from_other_bytes, 'no bytes': without_bytes}.items():
                with self.subTest(boundary=name):
                    self.assertEqual(self.locate(self.staged(changed), cache=cache),
                                     dict(status='transcript-unavailable'))
                    self.assertEqual(self.locate(self.staged(changed)), dict(status='transcript-unavailable'))
        self.assertEqual(read.call_count, 3)

    def test_changed_resolved_path_rejects_both_cached_and_fresh_reads(self):
        content, boundary = self.transcript([self.prompt(), id_line_row('gaid-1', uuid='line', parent='prompt')],
                                            turns=0)
        legacy = prefix_boundary(self.path, content, 0)
        cache = adapter.TranscriptCache()
        original = cache.snapshot(str(self.path), boundary)
        other = self.path.with_name('replacement.jsonl')
        self.path.rename(other)
        fixture_symlink(self.path, other)
        for captured in (boundary, legacy):
            with self.subTest(captured=captured):
                self.assertFalse(original.matches_boundary(captured))
                self.assertEqual(self.locate(self.staged(captured)), dict(status='transcript-unavailable'))
        other.write_bytes(b'{}\n')
        self.assertEqual(self.locate(self.staged(boundary), cache=cache), dict(status='transcript-unavailable'))

    def test_path_that_is_a_symlink_loop_is_a_read_failure(self):
        loop, other = self.path.with_name('loop.jsonl'), self.path.with_name('other.jsonl')
        fixture_symlink(loop, other)
        fixture_symlink(other, loop)
        boundary = tail_boundary(loop, b'', 0)
        with self.assertRaises(OSError):
            adapter.TranscriptSnapshot.read(str(loop), boundary)
        self.assertEqual(self.locate(self.staged(boundary)), dict(status='transcript-read-failed'))

    def test_row_nested_too_deeply_to_parse_is_passed_over(self):
        legacy, prompt = self.prompt(uuid='legacy'), self.prompt()
        content, boundary = self.transcript([legacy, prompt, id_line_row('gaid-1', uuid='line', parent='prompt')])
        deep = b'{"uuid": "deep", "nested": ' + b'[' * 400000 + b']' * 400000 + b'}\n'
        with self.assertRaises(RecursionError):  # the premise: this interpreter's parser refuses the row
            json.loads(deep)
        self.path.write_bytes(content + deep)
        self.assertEqual(self.locate(self.staged(boundary)), self.located(content, prompt))
        self.assertEqual(self.locate(observation(self.TEXT, boundary, native_prompt_id='typed')),
                         self.located(content, legacy))

    def test_sdk_row_after_a_partial_read_references_the_file_from_its_first_byte(self):
        brief = linked(shapes.desktop_sdk(self.TEXT), 'brief', self.PARENT)
        content, boundary = self.transcript([brief, id_line_row('gaid-1', uuid='line', parent='brief')], turns=12)
        cache = adapter.TranscriptCache()
        result = self.locate(self.staged(boundary), cache=cache)
        start, end = span(content, brief)
        self.assertGreater(cache.snapshot(str(self.path), boundary).base, 0)
        source = result.pop('native_source')
        self.assertEqual(result, self.located(content, brief, actor='sdk'))
        self.assertEqual(source['digest'], source_reference.text_digest(content[:end]))
        self.assertEqual(source_reference.source_bytes(source), content[:end])
        self.path.write_bytes(content[:start] + content[start:end].replace(b'Current', b'Changed') + content[end:])
        self.assertEqual(self.locate(self.staged(boundary), cache=cache), dict(status='transcript-unavailable'))
        self.assertIsNone(adapter.resolve_staged_input(self.staged(boundary), SESSION, {}, cache=cache))

    def test_sdk_row_whose_source_reference_is_refused_makes_the_transcript_unavailable(self):
        brief = linked(shapes.desktop_sdk(self.TEXT), 'brief', self.PARENT)
        _, boundary = self.transcript([brief, id_line_row('gaid-1', uuid='line', parent='brief')])
        refused = source_reference.SourceReferenceError('refused')
        with mock.patch.object(adapter, 'reference_source_prefix', side_effect=refused):
            self.assertEqual(self.locate(self.staged(boundary)), dict(status='transcript-unavailable'))

    def test_read_failure_is_reported_and_the_next_call_reads_again(self):
        prompt = self.prompt()
        content, boundary = self.transcript([prompt, id_line_row('gaid-1', uuid='line', parent='prompt')])
        cache = adapter.TranscriptCache()
        with mock.patch.object(Path, 'open', side_effect=PermissionError('denied')):
            self.assertEqual(self.locate(self.staged(boundary), cache=cache), dict(status='transcript-read-failed'))
            self.assertIsNone(adapter.resolve_staged_input(self.staged(boundary), SESSION, {}, cache=cache))
        self.assertEqual(self.locate(self.staged(boundary), cache=cache), self.located(content, prompt))

    def test_read_failure_while_digesting_an_sdk_prefix_is_reported(self):
        brief = linked(shapes.desktop_sdk(self.TEXT), 'brief', self.PARENT)
        _, boundary = self.transcript([brief, id_line_row('gaid-1', uuid='line', parent='brief')], turns=12)
        cache = adapter.TranscriptCache()
        self.assertGreater(cache.snapshot(str(self.path), boundary).base, 0)
        with mock.patch.object(Path, 'open', side_effect=PermissionError('denied')):
            self.assertEqual(self.locate(self.staged(boundary), cache=cache), dict(status='transcript-read-failed'))


if __name__ == '__main__':
    unittest.main()

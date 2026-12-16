"""Native transcript reader: Stop answer text and host input markers. Python standard library."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_context_adapter
import native_transcript
from native_transcript import assistant_text_this_turn, native_input_actor, stop_response_text
from source_reference import text_digest
from symlink_testing import fixture_symlink
from text_lines import committed_length


SESSION = 'reader'


def typed_human(text='Typed request.'):
    """Claude desktop 2.1.299 row for input the user typed."""
    return dict(type='user', sessionId=SESSION, entrypoint='claude-desktop', userType='external',
        promptSource='sdk', turnOrigin='human', origin=dict(kind='human'), isSidechain=False,
        promptId='typed', message=dict(role='user', content=[dict(type='text', text=text)]))


def desktop_sdk(text='Brief from the parent session.'):
    """Child-session brief or side-session note the desktop app starts as a turn."""
    return dict(type='user', sessionId=SESSION, entrypoint='claude-desktop', userType='external',
        promptSource='sdk', turnOrigin='sdk', isSidechain=False, promptId='brief',
        message=dict(role='user', content=text))


def queued(attachment):
    return dict(type='attachment', sessionId=SESSION, entrypoint='claude-desktop', userType='external',
        isSidechain=False, attachment=attachment)


def queued_human(text='Correction typed while Claude works.'):
    return queued(dict(type='queued_command', commandMode='prompt', origin=dict(kind='human'), humanTurn=True,
        prompt=text, source_uuid='source', timestamp='2026-10-21T10:07:52Z', delivery_id='delivery'))


def queued_human_with_image(text='Seen in the GitHub app.'):
    """Claude desktop 2.1.299 row for input the user typed with an image attached while Claude works."""
    row = queued_human(text)
    row['attachment'].update(
        prompt=[dict(type='image', source=dict(type='base64', media_type='image/png', data='iVBORw0KGgo=')),
                dict(type='text', text=text)],
        fileAttachments=[dict(file_name='IMG_0001.png', file_uuid='file-uuid', is_image=True)],
        inlinedImagePaths=['/tmp/IMG_0001.png'])
    return row


def queued_app_event(text='<ci-monitor-event>Auto-fix enabled.</ci-monitor-event>'):
    return queued(dict(type='queued_command', commandMode='prompt', prompt=text, source_uuid='source',
        timestamp='2026-10-21T09:19:00Z', delivery_id='delivery'))


def queued_peer(text='<agent-message from="worker">Subagent hand-back.</agent-message>'):
    return queued(dict(type='queued_command', commandMode='prompt', isMeta=True, prompt=text,
        origin={'kind': 'peer', 'handback': True, 'senderTaskId': 'worker', 'from': 'worker',
                'name': 'worker', 'body': 'result'},
        reminderId='reminder', source_uuid='source', timestamp='2026-10-15T16:13:00Z', delivery_id='delivery'))


class NativeInputActorTests(unittest.TestCase):
    def test_typed_human_and_cli_sdk_rows_keep_their_actors(self):
        self.assertEqual(native_input_actor(typed_human()), 'human')
        self.assertEqual(native_input_actor(dict(desktop_sdk(), entrypoint='sdk-cli')), 'sdk')

    def test_desktop_app_turn_is_sdk_context(self):
        self.assertEqual(native_input_actor(desktop_sdk()), 'sdk')

    def test_sdk_markers_outside_the_entrypoint_allowlist_stay_unknown(self):
        for entrypoint in ('claude-vscode', 'unknown', None, [], {}):
            with self.subTest(entrypoint=entrypoint):
                row = desktop_sdk()
                if entrypoint is None:
                    row.pop('entrypoint')
                else:
                    row['entrypoint'] = entrypoint
                self.assertIsNone(native_input_actor(row))

    def test_input_typed_while_claude_works_is_human(self):
        self.assertEqual(native_input_actor(queued_human()), 'human')

    def test_input_typed_with_an_image_while_claude_works_is_human(self):
        self.assertEqual(native_input_actor(queued_human_with_image()), 'human')
        self.assertTrue(native_transcript.is_prompt_row(queued_human_with_image()))

    def test_queued_human_prompt_without_a_known_block_shape_stays_unknown(self):
        variants = {
            'block without type': [dict(text='x')],
            'text block without text': [dict(type='text', text=5)],
            'prompt object': dict(type='text', text='x'),
            'prompt number': 5,
        }
        for name, prompt in variants.items():
            with self.subTest(variant=name):
                row = queued_human_with_image()
                row['attachment']['prompt'] = prompt
                self.assertIsNone(native_input_actor(row))

    def test_queued_app_event_is_non_human_context(self):
        self.assertEqual(native_input_actor(queued_app_event()), 'context')

    def test_queued_app_event_with_any_other_shape_stays_unknown(self):
        variants = {
            'human-turn key': lambda row: row['attachment'].update(humanTurn=False),
            'meta key': lambda row: row['attachment'].update(isMeta=True),
            'unknown origin': lambda row: row['attachment'].update(origin=dict(kind='unknown')),
            'reminder key': lambda row: row['attachment'].update(reminderId='reminder'),
            'other mode': lambda row: row['attachment'].update(commandMode='bash'),
            'prompt blocks': lambda row: row['attachment'].update(prompt=[dict(type='text', text='x')]),
            'cli entrypoint': lambda row: row.update(entrypoint='cli'),
            'invalid entrypoint': lambda row: row.update(entrypoint=[]),
            'no entrypoint': lambda row: row.pop('entrypoint'),
            'meta row': lambda row: row.update(isMeta=True),
            'sidechain row': lambda row: row.update(isSidechain=True),
        }
        for name, change in variants.items():
            with self.subTest(variant=name):
                row = queued_app_event()
                change(row)
                self.assertIsNone(native_input_actor(row))

    def test_queued_peer_hand_back_is_a_notification(self):
        self.assertEqual(native_input_actor(queued_peer()), 'notification')

    def test_queued_peer_without_the_hand_back_origin_stays_unknown(self):
        variants = {
            'no hand-back': lambda origin: origin.pop('handback'),
            'false hand-back': lambda origin: origin.update(handback=False),
            'other sender': lambda origin: origin.update({'from': 'someone-else'}),
            'empty sender': lambda origin: origin.update(senderTaskId='', **{'from': ''}),
            'cross-session shape': lambda origin: (origin.pop('handback'), origin.pop('senderTaskId'),
                                                   origin.update(fromSession='local_x', msg_id='m')),
        }
        for name, change in variants.items():
            with self.subTest(variant=name):
                row = queued_peer()
                change(row['attachment']['origin'])
                self.assertIsNone(native_input_actor(row))

    def test_task_notifications_stay_notifications(self):
        origin = dict(kind='task-notification', producer='session-task')
        user = dict(typed_human(), promptSource='system', turnOrigin='task_notification', origin=origin)
        attachment = queued(dict(type='queued_command', commandMode='task-notification', origin=origin,
                                 prompt='<task-notification>done</task-notification>'))
        self.assertEqual(native_input_actor(user), 'notification')
        self.assertEqual(native_input_actor(attachment), 'notification')

    def test_text_that_utf8_cannot_encode_never_matches_and_never_raises(self):
        text = 'Typed request.'
        binding = dict(input_char_count=len(text), input_digest='sha256:' + hashlib.sha256(text.encode()).hexdigest())
        broken = 'Typed \ud800equest.'  # Same length, so only the encoding can reject it.
        self.assertEqual(len(broken), len(text))
        self.assertFalse(native_transcript.matches_input_text(broken, binding))
        self.assertTrue(native_transcript.matches_input_text(
            [dict(type='text', text=broken), dict(type='text', text=text)], binding))


class HumanInputBoundaryTests(unittest.TestCase):
    def rows(self):
        return [typed_human('Earlier request.'),
                dict(type='assistant', sessionId=SESSION, isSidechain=False, message=dict(role='assistant',
                     content=[dict(type='tool_use', id='call', name='Read', input={})])),
                dict(type='user', sessionId=SESSION, isSidechain=False, message=dict(role='user',
                     content=[dict(type='tool_result', tool_use_id='call', content='result')])),
                dict(type='assistant', sessionId=SESSION, isSidechain=False, message=dict(role='assistant',
                     content=[dict(type='text', text='Earlier answer.')])),
                queued_human('Correction typed while Claude works.')]

    def test_tool_activity_starts_at_input_typed_while_claude_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / (SESSION + '.jsonl')
            path.write_text(''.join(json.dumps(row) + '\n' for row in self.rows()), encoding='utf-8')
            result = native_transcript.native_tool_activity('claude', SESSION,
                dict(session_id=SESSION, transcript_path=str(path)))
        self.assertEqual(result, dict(status='absent', reason='current-turn-has-no-tool-call'))

    def test_stop_text_starts_at_input_typed_while_claude_works(self):
        rows = self.rows()
        self.assertEqual(assistant_text_this_turn(rows), '')
        answer = dict(type='assistant', sessionId=SESSION, isSidechain=False, message=dict(role='assistant',
                      content=[dict(type='text', text='Answer to the correction.')]))
        self.assertEqual(assistant_text_this_turn([*rows, answer]), 'Answer to the correction.')


class StopResponseTextTests(unittest.TestCase):
    def test_codex_transcript_answer_requires_matching_hook_and_current_turn(self):
        cases = (({'turn_id': 'current-turn'}, {'turn_id': 'current-turn'}, 'ANSWER'),
                 ({}, None, ''), ({}, {}, ''),
                 ({'turn_id': 'other-turn'}, {'turn_id': 'other-turn'}, ''))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'rollout.jsonl'
            for hook_turn, metadata, expected in cases:
                with self.subTest(hook_turn=hook_turn, metadata=metadata):
                    answer = dict(type='message', role='assistant',
                                  content=[dict(type='output_text', text='ANSWER')])
                    if metadata is not None:
                        answer['internal_chat_message_metadata_passthrough'] = metadata
                    rows = [dict(type='session_meta', payload=dict(id='current')),
                            dict(type='turn_context', payload=dict(turn_id='current-turn')),
                            dict(type='response_item', payload=answer)]
                    path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
                    hook = dict(session_id='current', transcript_path=str(path), **hook_turn)
                    self.assertEqual(stop_response_text(hook), expected)

    def test_transcript_fallback_keeps_a_record_with_a_line_separator(self):
        text = 'first\u2028second'
        rows = [dict(type='session_meta', payload=dict(id='current')),
                dict(type='turn_context', payload=dict(turn_id='turn')),
                dict(type='response_item', payload=dict(type='message', role='assistant',
                     internal_chat_message_metadata_passthrough=dict(turn_id='turn'),
                     content=[dict(type='output_text', text=text)]))]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'rollout.jsonl'
            path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')
            hook_payload = dict(session_id='current', turn_id='turn', transcript_path=str(path))
            self.assertEqual(stop_response_text(hook_payload), text)


class AppendBoundaryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name).resolve() / '한글.jsonl'

    def expected(self, raw):
        offset = committed_length(raw)
        tail = raw[max(0, offset - 4096):offset]
        return dict(path=str(self.path), offset=offset, tail_length=len(tail), tail_digest=text_digest(tail))

    def test_capture_stops_after_the_last_lf_even_at_either_end_of_a_read_block(self):
        prefix = b'{"row":1}\r\n' * 10000
        for unfinished in (0, 1, 65535, 65536, 65537, 131071):
            with self.subTest(unfinished=unfinished):
                raw = prefix + b'x' * unfinished
                self.path.write_bytes(raw)
                self.assertEqual(native_transcript.capture_append_boundary(str(self.path)), self.expected(raw))

    def test_capture_keeps_only_complete_bytes_in_short_or_unfinished_files(self):
        link = self.path.with_name('link.jsonl')
        for path in (self.path, link):
            with self.subTest(path=path.name):
                if path == link:
                    fixture_symlink(link, self.path)
                for raw in (b'', b'first\nnext', b'first\n' + b'x' * 65535, b'x' * 70000):
                    with self.subTest(length=len(raw)):
                        self.path.write_bytes(raw)
                        self.assertEqual(native_transcript.capture_append_boundary(str(path)), self.expected(raw))

    def test_capture_distinguishes_a_missing_file_from_a_read_failure(self):
        self.assertEqual(native_transcript.capture_append_boundary(str(self.path)), self.expected(b''))
        self.assertIsNone(native_transcript.capture_append_boundary(str(self.path.parent)))
        self.assertIsNone(native_transcript.capture_append_boundary(self.path.name))
        self.assertIsNone(native_transcript.capture_append_boundary(None))

    def test_capture_reads_at_most_the_unfinished_row_one_block_and_the_tail(self):
        prefix = b'{"row":1}\n' * 105000
        for unfinished in (0, 65535, 65536, 131071):
            with self.subTest(unfinished=unfinished):
                raw = prefix + b'x' * unfinished
                self.path.write_bytes(raw)
                sizes = []
                with self.path.open('rb') as stream:
                    read = stream.read

                    def counted(size=-1):
                        chunk = read(size)
                        sizes.append(len(chunk))
                        return chunk

                    with mock.patch.object(Path, 'open', return_value=stream), mock.patch.object(stream, 'read', counted):
                        result = native_transcript.capture_append_boundary(str(self.path))
                self.assertLessEqual(sum(sizes), unfinished + 4096 + 65536)
                self.assertLessEqual(max(sizes), 65536)
                self.assertEqual(result, self.expected(raw))


class CursorReadTests(unittest.TestCase):
    """A stored position is reused only while the bytes before it are the bytes its entry recorded."""

    ROWS = b''.join(b'{"row":%d}\n' % number for number in range(6))  # ten bytes a row

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name).resolve()
        self.path = self.folder / 'transcript.jsonl'
        self.path.write_bytes(self.ROWS)

    def entry(self, offset):
        return dict(offset=offset, **native_transcript.cursor_tail(self.ROWS[:offset]))

    def read(self, entry, start, **options):
        return native_transcript.read_appended(str(self.path), lambda key: (entry, start), **options)

    def test_cursor_key_is_the_resolved_path_without_file_identity(self):
        key = native_transcript.cursor_key(str(self.path))
        self.assertEqual(key, str(self.path))
        link = self.folder / 'link.jsonl'
        for path in (self.path, link):
            with self.subTest(path=path.name):
                if path == link:
                    fixture_symlink(link, self.path)
                self.assertEqual(native_transcript.cursor_key(str(path)), key)
                self.path.unlink()
                self.path.write_bytes(b'{"replaced":true}\n')
                self.assertEqual(native_transcript.cursor_key(str(self.path)), key)
                self.assertEqual(claude_context_adapter.TranscriptSnapshot(b'').cursor_key(str(path)), key)

    def test_cursor_tail_covers_at_most_the_last_4096_bytes(self):
        short, long = b'row\n', b'x' * 5000 + b'\n'
        self.assertEqual(native_transcript.cursor_tail(short),
                         dict(tail_length=len(short), tail_digest=native_transcript.text_digest(short)))
        self.assertEqual(native_transcript.cursor_tail(long),
                         dict(tail_length=4096, tail_digest=native_transcript.text_digest(long[-4096:])))
        self.assertEqual(native_transcript.cursor_tail(b''),
                         dict(tail_length=0, tail_digest=native_transcript.text_digest(b'')))

    def test_tail_matches_requires_the_recorded_length_line_end_and_digest(self):
        tail = b'{"row":1}\n'
        entry = native_transcript.cursor_tail(tail)
        self.assertTrue(native_transcript.tail_matches(tail, entry))
        self.assertTrue(native_transcript.tail_matches(b'', native_transcript.cursor_tail(b'')))
        self.assertFalse(native_transcript.tail_matches(tail[1:], entry))
        self.assertFalse(native_transcript.tail_matches(b'{"row":2}\n', entry))
        unfinished = b'{"row":1} '
        self.assertFalse(native_transcript.tail_matches(unfinished, native_transcript.cursor_tail(unfinished)))

    def test_read_appended_starts_where_a_valid_entry_allows(self):
        entry = self.entry(30)
        appended = self.read(entry, 30)
        self.assertEqual(appended, dict(cursor_key=native_transcript.cursor_key(str(self.path)), base=30,
                                        raw=self.ROWS[30:], before=self.ROWS[:30], first_line=self.ROWS[:10]))
        self.assertEqual(len(appended['raw']), self.path.stat().st_size - entry['offset'])
        earlier = self.read(entry, 20, strict=True)
        self.assertEqual((earlier['base'], earlier['raw'], earlier['before']), (20, self.ROWS[20:], self.ROWS[:20]))

    def test_read_appended_without_a_usable_position_reads_from_the_first_byte(self):
        for name, select in (('no entry', lambda key: None), ('entry at the first byte', lambda key: (self.entry(0), 0))):
            with self.subTest(select=name):
                appended = native_transcript.read_appended(str(self.path), select, strict=True)
                self.assertEqual((appended['base'], appended['raw'], appended['before'], appended['first_line']),
                                 (0, self.ROWS, b'', self.ROWS[:10]))

    def test_read_appended_does_not_trust_an_entry_the_file_no_longer_matches(self):
        longer = self.ROWS + b'{"row":6}\n'
        cases = {
            'position beyond the file': (dict(offset=70, **native_transcript.cursor_tail(longer)), 70),
            'position inside a row': (dict(offset=35, **native_transcript.cursor_tail(self.ROWS[:35])), 35),
            'other bytes before the position': (dict(self.entry(30), tail_digest=native_transcript.text_digest(b'other')), 30),
            'start after the position': (self.entry(30), 40),
            'start before the file': (self.entry(30), -1),
            'no recorded bytes': (dict(offset=30, **native_transcript.cursor_tail(b'')), 30),
            'more recorded bytes than the position': (dict(self.entry(30), tail_length=31), 30),
        }
        for name, (entry, start) in cases.items():
            with self.subTest(entry=name):
                self.assertIsNone(self.read(entry, start, strict=True))
                appended = self.read(entry, start)
                self.assertEqual((appended['base'], appended['raw'], appended['before']), (0, self.ROWS, b''))

    def test_read_appended_accepts_the_same_bytes_in_a_new_file_at_the_path(self):
        entry = self.entry(30)
        copied = self.folder / 'copied.jsonl'
        copied.write_bytes(self.ROWS)
        self.path.unlink()
        copied.rename(self.path)
        self.assertEqual(self.read(entry, 30, strict=True)['base'], 30)

    def test_read_appended_returns_at_most_4096_bytes_before_the_position(self):
        rows = b''.join(b'{"row":%04d}\n' % number for number in range(500))  # thirteen bytes a row
        self.path.write_bytes(rows)
        offset = 13 * 400
        appended = self.read(dict(offset=offset, **native_transcript.cursor_tail(rows[:offset])), offset, strict=True)
        self.assertEqual(appended['before'], rows[offset - 4096:offset])
        self.assertEqual(appended['first_line'], rows[:13])
        self.assertEqual(appended['raw'], rows[offset:])


class CodexOwnershipTests(unittest.TestCase):
    def test_header_lookup_does_not_parse_inherited_history_and_checks_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            path = home / 'sessions' / 'rollout-child.jsonl'
            path.parent.mkdir()
            header = dict(type='session_meta', payload=dict(id='child', forked_from_id='parent',
                parent_thread_id='parent', model_provider='ghost_alice_context'))
            path.write_text(json.dumps(header) + '\n' + 'unparsed history\n')
            self.assertEqual(native_transcript.codex_transcript_path(str(home), 'child'), str(path.resolve()))
            self.assertEqual(native_transcript.codex_transcript_path(str(home), 'child',
                model_provider='ghost_alice_context'), str(path.resolve()))
            self.assertIsNone(native_transcript.codex_transcript_path(str(home), 'child', model_provider='other'))

    def test_fork_metadata_binds_owner_and_current_turn_without_accepting_unrelated_headers(self):
        header = dict(type='session_meta', payload=dict(id='child', forked_from_id='parent', parent_thread_id='parent'))
        parent = dict(type='session_meta', payload=dict(id='parent'))
        message = dict(type='message', role='user', content=[dict(type='input_text', text='current input')],
            internal_chat_message_metadata_passthrough=dict(turn_id='turn', content_item_kinds=['user.text']))
        call = dict(type='function_call', call_id='call', name='read', arguments='{}',
            internal_chat_message_metadata_passthrough=dict(turn_id='turn'))
        answer = dict(type='message', role='assistant', content=[dict(type='output_text', text='current answer')],
            internal_chat_message_metadata_passthrough=dict(turn_id='turn'))
        rows = [header, parent, dict(type='turn_context', payload=dict(turn_id='turn')),
                *[dict(type='response_item', payload=payload) for payload in (message, call, answer)]]
        binding = dict(input_digest=native_transcript.text_digest('current input'), input_char_count=13)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'native.jsonl'
            hook = dict(session_id='child', turn_id='turn', transcript_path=str(path))
            for extra in (None, dict(type='session_meta', payload=dict(id='unrelated')),
                          dict(type='turn_context', payload=dict(turn_id='later'))):
                with self.subTest(extra=extra):
                    path.write_text(''.join(json.dumps(row) + '\n' for row in rows + ([extra] if extra else [])))
                    self.assertEqual(stop_response_text(hook), '' if extra else 'current answer')
                    self.assertEqual(native_transcript.native_tool_activity('codex', 'child', hook,
                        input_observation=binding)['status'], 'unavailable' if extra else 'observed')


if __name__ == '__main__':
    unittest.main()

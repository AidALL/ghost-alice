"""Exercise native delegation capture against an isolated store and real Stop handler."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger_access
import stop_notice

SENDER = '12345678-0000-4000-8000-123456789abc'
RECEIVER = '87654321-0000-4000-8000-123456789abc'
CREATE = 'app_tool_create_thread'
FOLLOW = 'app_tool_send_message'
RESUME = 'resume_interrupted_task'


def envelope(text):
    return (f'<codex_delegation>\n  <source_thread_id>{SENDER}</source_thread_id>\n'
            f'  <input>{text}</input>\n</codex_delegation>')


def item(turn, **payload):
    return dict(type='response_item', payload=dict(**payload,
                internal_chat_message_metadata_passthrough=dict(turn_id=turn)))


class ReplyTraces(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.coords = dict(root=home / 'ledger', platform='codex', session_id=RECEIVER)
        self.env = ledger_access.source_environment('codex', RECEIVER, root=self.coords['root'],
            environment=dict(HOME=tmp.name, USERPROFILE=tmp.name, CODEX_HOME=str(home / '.codex'),
                             GHOST_ALICE_GHOST_ROOT=str(home / 'runtime')))
        self.path = home / '.codex' / 'sessions' / '2026' / f'rollout-test-{RECEIVER}.jsonl'
        self.path.parent.mkdir(parents=True)
        self.core = ledger_access.load_ledger()
        with self.core.storage_transaction(self.coords['root']):
            pass

    def rows(self, turn, event_id, text, answer, *, trigger=CREATE, final_turn=None):
        attr = dict(turn_trigger=trigger, turn_id=turn, parent_turn_id='sender-turn', root_turn_id='sender-turn')
        rows = [dict(type='session_meta', payload=dict(id=RECEIVER, session_id=RECEIVER)),
                dict(type='event_msg', payload=dict(type='task_started', turn_id=turn, turn_attribution=attr))]
        if text is not None:
            rows.append(item(turn, type='function_call_output', namespace='codex_app', id=event_id,
                             name='send_message_to_thread' if trigger == FOLLOW else 'create_thread',
                             output=envelope(text)))
        rows.append(item(final_turn or turn, type='message', role='assistant', phase='final_answer',
                         id=f'msg_{turn}', content=[dict(type='output_text', text=answer)]))
        return rows

    def deliver(self, rows, turn, answer):
        self.path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
        hook = dict(session_id=RECEIVER, turn_id=turn, transcript_path=str(self.path),
                    last_assistant_message=answer)
        result = stop_notice.build_stop_notice('codex', hook, self.env)
        self.assertNotIn('reply_error', result)
        return result['reply_key']

    def submit(self, turn, event_id, text, answer, **options):
        return self.deliver(self.rows(turn, event_id, text, answer, **options), turn, answer)

    def traces(self, **options):
        return self.core.reply_traces(**self.coords, **options)

    def test_resent_event_deduplicated_while_identical_text_preserved(self):
        key = self.submit('turn-1', 'evt-1', '동일 위임 문구', '첫 답변')
        self.assertEqual(self.submit('turn-1', 'evt-1', '동일 위임 문구', '첫 답변'), key)
        self.assertEqual(len(self.traces()), 1)
        self.submit('turn-2', 'evt-2', '동일 위임 문구', '첫 답변', trigger=FOLLOW)
        rows = self.traces()
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]['reply_key'], rows[1]['reply_key'])
        for row, event in zip(rows, ('evt-1', 'evt-2')):
            self.assertEqual(row['kind'], 'delegation')
            self.assertEqual(row['request']['event_id'], event)
            self.assertEqual(row['request']['text'], '동일 위임 문구')

    def test_replay_after_appended_events_and_later_turns(self):
        first = self.rows('one', '1', 'first', 'a')
        second = self.rows('two', '2', 'second', 'b', trigger=FOLLOW)
        key = self.deliver(first, 'one', 'a')
        for extra in ([first[2]], [first[3]], first[2:], second[1:]):
            self.assertEqual(self.deliver(first + extra, 'one', 'a'), key)
        self.assertEqual(len(self.traces()), 1)

    def test_steer_keeps_earlier_delegation_and_parent_without_changing_explicit_target(self):
        self.core.record_turn(**dict(self.coords, session_id=SENDER), raw_input='sender question',
                              recording_path='hook', link_key='sender-turn')
        self.core.record_turn(**self.coords, raw_input='steer', recording_path='hook', link_key='turn')
        state = self.core.read_session_state(**self.coords)
        event = state['latest_input_event_id']
        self.core.record_turn(**self.coords, intent_delta={'routing_summary': 'Answer steer'},
                              expected_input_event_id=event, expected_revision=state['ledger_revision'])
        rows = self.rows('turn', 'evt', 'earlier request', 'result')
        rows.insert(3, item('turn', type='message', role='user', content=[]))
        key = self.deliver(rows, 'turn', 'result')
        row, = self.traces(include_parent=True)
        self.assertEqual(self.core.replies_for_input(**self.coords, input_event_id=event), [key])
        self.assertEqual((row['kind'], row['request']['text']), ('direct', 'steer'))
        observed, = row['observed_requests']
        self.assertEqual(observed['text'], 'earlier request')
        self.assertEqual(observed['parent']['inputs'][0]['text'], 'sender question')

    def test_missing_final_keeps_parent_of_unbound_request(self):
        self.core.record_turn(**dict(self.coords, session_id=SENDER), raw_input='sender question',
                              recording_path='hook', link_key='sender-turn')
        self.deliver(self.rows('t', 'evt', 'earlier request', 'result')[:-1], 't', 'result')
        row, = self.traces(include_parent=True)
        self.assertIsNone(row['request'])
        self.assertEqual(row['observed_requests'][0]['parent']['inputs'][0]['text'], 'sender question')

    def test_followup_send_message_distinguished_from_resume(self):
        self.submit('turn-1', 'evt-1', '초기 위임 요청', '초기 답변')
        self.submit('turn-2', 'evt-2', '후속 위임 요청', '후속 답변', trigger=FOLLOW)
        self.submit('turn-3', 'evt-3', None, '재개 후 답변', trigger=RESUME)
        rows = self.traces()
        self.assertEqual(len({r['reply_key'] for r in rows}), 3)
        self.assertEqual([r['kind'] for r in rows], ['delegation', 'delegation', 'resume'])
        self.assertEqual([r['request']['text'] for r in rows[:2]], ['초기 위임 요청', '후속 위임 요청'])
        self.assertIsNone(rows[2]['request'])

    def test_delayed_reply_with_wrong_final_turn_not_misattributed(self):
        key = self.submit('turn-1', 'evt-1', '첫 위임', '첫 정상 답변')
        self.submit('turn-2', 'evt-2', '둘째 위임', '미매칭 턴 지연 답변', trigger=FOLLOW, final_turn='turn-99')
        self.submit('turn-3', 'evt-3', '셋째 위임', '과거 턴 오착 지연 답변', trigger=FOLLOW, final_turn='turn-1')
        rows = self.traces()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]['reply_key'], key)
        for delayed in rows[1:]:
            self.assertEqual(delayed['kind'], 'unknown')
            self.assertIsNone(delayed['request'])
            self.assertEqual(len(delayed['observed_requests']), 1)

    def test_event_id_reused_on_another_turn_does_not_move_the_request(self):
        self.submit('t1', 'id', 'first', 'one')
        self.submit('t2', 'id', 'second', 'two', trigger=FOLLOW)
        first, second = self.traces()
        self.assertEqual(first['request']['text'], 'first')
        self.assertIsNone(second['request'])
        self.assertEqual(second['status'], 'event-id-conflict')

    def test_parent_original_and_exact_bodies_survive_export_without_transcript(self):
        parent = dict(self.coords, session_id=SENDER)
        self.core.record_turn(**parent, raw_input='원래 요청', recording_path='hook', link_key='sender-turn')
        text, answer = ' \r\n한글 & < </input>\n  ', '  응답\r\n'
        key = self.submit('t1', 'e1', text, answer)
        self.path.unlink()
        row, = self.traces(reply_key=key, include_parent=True)
        self.assertEqual(row['parent']['inputs'][0]['text'], '원래 요청')
        self.assertEqual(row['parent']['turn_id'], 'sender-turn')
        self.assertEqual(row['request']['text'], text)
        self.assertEqual(row['request']['source_session_id'], SENDER)
        self.assertEqual(row['text'], answer)
        self.assertEqual(row['turn_id'], 't1')
        self.assertIsNone(row['input_event_id'])
        self.assertEqual(self.core.read_session_events(**self.coords), [])
        env = {k:v for k,v in os.environ.items() if not k.startswith(('CODEX_', 'GHOST_ALICE_'))}
        env.update(self.env)
        cmd = [sys.executable, '-B', str(Path(__file__).with_name('completion_assessment.py')),
               'trace-replies', '--jsonl', '--include-parent']
        export = subprocess.run(cmd, env=env, capture_output=True, check=True)
        self.assertEqual(json.loads(export.stdout), row)
        with self.core._read_connection(self.coords['root']) as db:
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            for table in ('core_input_texts', 'core_reply_links'):
                self.assertEqual(db.execute('SELECT count(*) FROM ' + table + ' WHERE session_id=?',
                                            (RECEIVER,)).fetchone(), (0,))

    def test_untrusted_or_conflicting_evidence_never_binds(self):
        for change in ('tag-only', 'wrong-host', 'wrong-owner', 'wrong-trigger', 'wrong-turn',
                       'no-final', 'different-body', 'steer', 'ambiguous', 'bad-header', 'after-final'):
            with self.subTest(change=change):
                rows = self.rows(change, change, 'sample', 'answer')
                p = rows[2]['payload']
                if change == 'tag-only':
                    rows[1]['payload']['turn_attribution']['turn_trigger'] = 'composer'
                elif change == 'wrong-host':
                    p['namespace'] = 'fake'
                elif change == 'wrong-owner':
                    rows[0]['payload']['id'] = SENDER
                elif change == 'wrong-trigger':
                    p['name'] = 'send_message_to_thread'
                elif change == 'wrong-turn':
                    p['internal_chat_message_metadata_passthrough']['turn_id'] = 'another'
                elif change == 'no-final':
                    rows.pop()
                elif change == 'different-body':
                    rows[-1]['payload']['content'][0]['text'] = 'another'
                elif change == 'steer':
                    rows.insert(3, item(change, type='message', role='user', content=[]))
                elif change == 'ambiguous':
                    rows.insert(3, self.rows(change, 'another-id', 'second', 'answer')[2])
                elif change == 'bad-header':
                    p['output'] = 'not an envelope'
                elif change == 'after-final':
                    rows[2], rows[3] = rows[3], rows[2]
                key = self.deliver(rows, change, 'answer')
                row, = self.traces(reply_key=key)
                self.assertEqual(row['text'], 'answer')
                self.assertIsNone(row['request'])
                if change == 'ambiguous':
                    self.assertEqual(len(row['observed_requests']), 2)

    def test_clipped_body_is_flagged_and_no_parent_is_invented(self):
        rows = self.rows('t', 'e', 'fragment', 'a')
        rows[2]['payload']['output'] = envelope('fragment').split('</input>')[0]
        self.deliver(rows, 't', 'a')
        row, = self.traces(include_parent=True)
        self.assertEqual(row['request']['text'], 'fragment')
        self.assertEqual(row['request']['status'], 'truncated')
        self.assertEqual(row['parent']['status'], 'unavailable')

    def capture(self, turn, key=None, ok=True):
        env = {k:v for k,v in os.environ.items() if not k.startswith(('CODEX_', 'GHOST_ALICE_'))}
        env.update(self.env)
        cmd = [sys.executable, '-B', str(Path(__file__).with_name('completion_assessment.py')),
               'capture-delegation', '--turn-id', turn]
        if key:
            cmd.extend(['--reply-key', key])
        p = subprocess.run(cmd, env=env, capture_output=True)
        self.assertEqual(p.returncode == 0, ok, p.stdout + p.stderr)

    def test_named_turn_capture_without_stop_never_imports_an_answer(self):
        rows = self.rows('t', 'e', 'delegated', 'not delivered')
        self.path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
        self.capture('t')
        self.capture('t')
        only, = self.traces()
        self.assertIsNone(only['reply_key'])
        self.assertEqual(only['status'], 'no-reply')
        self.assertEqual(only['request']['text'], 'delegated')
        self.submit('t', 'e', 'delegated', 'not delivered')
        row, = self.traces()
        self.assertEqual(row['kind'], 'delegation')

    def test_late_final_needs_matching_original_observation_and_explicit_key(self):
        rows = self.rows('turn', 'e', 'task', 'answer')
        key = self.deliver(rows[:-1], 'turn', 'answer')
        self.assertIsNone(self.traces()[0]['request'])
        self.path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
        self.capture('other', key, ok=False)
        self.capture('turn', key)
        self.capture('turn', key)
        self.assertEqual(self.deliver(rows, 'turn', 'answer'), key)
        row, = self.traces()
        self.assertEqual(row['request']['text'], 'task')
        self.assertIsNone(row['input_event_id'])
        self.assertEqual(row['reply_key'], key)

    def test_inherited_fork_cannot_supply_current_delegation(self):
        rows = self.rows('turn', 'e', 'task', 'answer')
        rows[0]['payload']['forked_from_id'] = SENDER
        self.deliver(rows, 'turn', 'answer')
        row, = self.traces()
        self.assertIsNone(row['request'])
        self.assertEqual(row['observed_requests'], [])

    def test_same_final_replayed_after_explicit_assignment_keeps_original_key(self):
        self.core.record_turn(**self.coords, raw_input='steer', recording_path='hook', link_key='turn')
        rows = self.rows('turn', 'e', 'task', 'answer')
        rows.insert(3, item('turn', type='message', role='user', content=[]))
        key = self.deliver(rows, 'turn', 'answer')
        state = self.core.read_session_state(**self.coords)
        event = state['latest_input_event_id']
        self.core.record_turn(**self.coords, intent_delta={'routing_summary': 'Respond'},
                              expected_input_event_id=event, expected_revision=state['ledger_revision'])
        for _ in range(2):
            self.assertEqual(self.deliver(rows, 'turn', 'answer'), key)
        self.assertEqual(self.core.replies_for_input(**self.coords, input_event_id=event), [])
        self.assertEqual(len(self.traces()), 1)

    def test_replayed_stop_with_late_host_final_before_manual_capture(self):
        rows = self.rows('turn', 'e', 'task', 'answer')
        key = self.deliver(rows[:-1], 'turn', 'answer')
        self.assertEqual(self.deliver(rows, 'turn', 'answer'), key)
        self.capture('turn', key)
        row, = self.traces()
        self.assertEqual((row['reply_key'], row['kind']), (key, 'delegation'))

    def test_late_final_never_merges_a_different_pending_answer(self):
        rows = self.rows('turn', 'e', 'task', 'answer')
        old = self.deliver(rows[:-1], 'turn', 'other')
        key = self.deliver(rows, 'turn', 'answer')
        self.assertNotEqual(old, key)
        self.capture('turn', old, ok=False)
        self.assertEqual([row['kind'] for row in self.traces()], ['unknown', 'delegation'])

    def test_legacy_unlinked_and_explicit_replies_retain_original_keys(self):
        old = self.deliver([], 'old', 'earlier')
        self.core.record_turn(**self.coords, raw_input='question', recording_path='hook', link_key='direct')
        state = self.core.read_session_state(**self.coords)
        event = state['latest_input_event_id']
        self.core.record_turn(**self.coords, intent_delta={'routing_summary': 'Respond'},
                              expected_input_event_id=event, expected_revision=state['ledger_revision'])
        key = self.deliver([], 'direct', 'answer')
        self.submit('t', 'id', 'task', 'result')
        before, direct, delegated = self.traces()
        self.assertEqual((before['reply_key'], before['kind']), (old, 'unknown'))
        self.assertEqual((direct['reply_key'], direct['kind'], direct['request']['text']), (key, 'direct', 'question'))
        self.assertEqual(delegated['kind'], 'delegation')
        self.assertEqual(self.core.replies_for_input(**self.coords, input_event_id=event), [key])

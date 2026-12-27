"""Exercise the installed project adapter with a private fake Aside home."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
QUESTION = '  같은 내용 & <tag>\r\n다음 줄  '
ANSWER = '  답변\n완료  '


class ExchangePublicationTests(unittest.TestCase):
    def test_exchange_files_appear_complete_and_never_replace_existing_data(self):
        from platforms.aside import sync

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            for name in ('receipt.json', 'result.json'):
                with self.subTest(name=name):
                    target = folder / name
                    visible = []

                    class ObservedPayload(dict):
                        def items(self):
                            visible.append(target.exists())
                            return super().items()

                    sync._publish(folder, name, ObservedPayload(status='ready'))
                    self.assertEqual(visible, [False])
                    self.assertEqual(json.loads(target.read_bytes()), {'status': 'ready'})
                    with self.assertRaises(FileExistsError):
                        sync._publish(folder, name, {'status': 'replacement'})
                    self.assertEqual(json.loads(target.read_bytes()), {'status': 'ready'})
                    target.unlink()
                    self.assertEqual(list(folder.iterdir()), [])

    def test_failed_exchange_serialization_leaves_the_name_available_for_retry(self):
        from platforms.aside import sync

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            with self.assertRaises(TypeError):
                sync._publish(folder, 'result.json', {'bad': object()})
            self.assertEqual(list(folder.iterdir()), [])
            sync._publish(folder, 'result.json', {'ok': True})
            self.assertEqual(json.loads((folder / 'result.json').read_bytes()), {'ok': True})


class AsideSync(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.project = self.home / 'project'
        self.project.mkdir()
        self.ledger = self.home / 'isolated'
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(('CODEX_', 'GHOST_ALICE_'))}
        self.env.update(HOME=tmp.name, USERPROFILE=tmp.name, PYTHONUTF8='1',
                        GHOST_ALICE_GHOST_ROOT=str(self.home / 'runtime'),
                        GHOST_ALICE_SESSION_INTENT_ROOT=str(self.ledger))
        self.script = self.project / '.agents/ghost-alice/aside_sync.py'
        self.cli(ROOT / 'scripts/project_adapters.py', 'install', 'aside', '--project', str(self.project))
        self.assertTrue(self.script.is_file())
        self.path = self.home / '.aside/u/0/state.db'
        self.path.parent.mkdir(parents=True)
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE projects(id, workspace_path);
            CREATE TABLE sessions(id, project_id, cwd, trigger, parent_id, branched_from,
                                  detached_from_project, incognito, ephemeral);
            CREATE TABLE session_turns(id INTEGER PRIMARY KEY,session_id,turn_id,user_message,
                final_assistant_message,finished_at,aborted_at,resume_attempts,steering_messages);
        """)
        self.db.execute("INSERT INTO projects VALUES('project',?)", (str(self.project),))
        trigger = json.dumps(dict(type='user', source='tasks-page'))
        self.db.execute("INSERT INTO sessions VALUES('test-id','project',?,?,NULL,NULL,0,0,0)",
                        (str(self.project), trigger))
        self.turn('turn-1', 'reply-1')
        self.turn('turn-2', 'reply-2')

    def cli(self, script, *args, ok=True):
        result = subprocess.run([sys.executable, '-B', str(script), *args], cwd=self.home, env=self.env,
                                capture_output=True, encoding='utf-8')
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stdout if ok else result.stderr

    def turn(self, turn, reply, *, session='test-id', question=QUESTION, parts=(ANSWER,), commit=True):
        prompt = [dict(role='system-message', content='never store this'), dict(role='user', content=question)]
        final = [dict(role='assistant', responseId=reply, stopReason='stop',
                      content=[dict(type='text', text=text) for text in parts])]
        self.db.execute("""INSERT INTO session_turns VALUES(NULL,?,?,?,?,42,NULL,0,'[]')""",
                        (session, turn, json.dumps(prompt), json.dumps(final)))
        if commit:
            self.db.commit()

    def sync(self, profile='0', session='test-id', **options):
        return self.cli(self.script, '--profile', profile, '--session-id', session, **options)

    def traces(self, session='test-id'):
        self.env.update(GHOST_ALICE_PLATFORM='aside', GHOST_ALICE_SESSION_ID=session)
        return json.loads(self.cli(self.project / '.agents/skills/_shared/completion_assessment.py', 'trace-replies'))

    def open_turn(self, session, turn='pending'):
        prompt = [dict(role='system-message', content='never store this'), dict(role='user', content=QUESTION)]
        self.db.execute("""INSERT INTO session_turns VALUES(NULL,?,?,?,NULL,NULL,NULL,0,'[]')""",
                        (session, turn, json.dumps(prompt)))
        self.db.commit()

    def receipt(self, session='test-id', **options):
        return self.cli(self.script, '--profile', '0', '--session-id', session, '--receipt', **options)

    def finish_turn(self):
        self.db.execute("""UPDATE session_turns SET finished_at=50,final_assistant_message=
            (SELECT json_set(final_assistant_message,'$[0].responseId','final') FROM session_turns WHERE id=1)
            WHERE turn_id='pending'""")
        self.db.commit()

    def register_route(self, receipt):
        skills = self.project / '.agents/skills'
        owner = dict(platform=receipt['platform'], session_id=receipt['session_id'])
        args = ('--root', receipt['ledger_root'], '--platform', owner['platform'], '--session-id', owner['session_id'],
                '--expected-input-event-id', receipt['input_event_id'])
        ledger = skills / 'session-intent-analyzer/scripts/session_intent_ledger.py'
        snapshot = json.loads(self.cli(ledger, *args, '--snapshot'))
        unit = dict(work_unit_id='answer', contract_revision=1)
        delta = dict(current_goal='Answer the pending question',
                     acceptance_criteria=[dict(unit, id='AC1', source='user-said', summary='Answer this question')])
        updated = json.loads(self.cli(ledger, *args, '--expected-revision', str(snapshot['ledger_revision']),
                                      '--delta-json', json.dumps(delta)))
        candidate = dict(schema_version='response-route.v2',
                         declared_remaining_work=dict(schema_version='declared-remaining-work.v1',
                                                      control='active', items=[]),
                         routing_surface=dict(response_mode='normal', boundary_contract='required',
                                              reason='Use the exact open input'),
                         work_units=[dict(unit, kind='execution', selectable=True, owner=owner)],
                         selected_work_unit_ids=['answer'], selected_criteria=[dict(unit, criterion_id='AC1')])
        return json.loads(self.cli(skills / '_shared/response_route.py', *args, '--boundary-ref', 'boundary-1',
                                   '--expected-revision', str(updated['ledger_revision']),
                                   '--candidate-json', json.dumps(candidate)))

    def test_local_selection_requires_exact_open_input_and_is_atomic(self):
        self.open_turn('test-id')
        with subprocess.Popen([sys.executable, '-B', str(self.script), '--profile', '0', '--session-id',
                               'test-id', '--watch', '--watch-seconds', '6', '--exchange'],
                              cwd=self.home, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, encoding='utf-8') as proc:
            line = proc.stdout.readline()
            self.assertIn('exchange', line)
            folder = self.project / json.loads(line)['exchange']
            for _ in range(80):
                if (folder / 'receipt.json').exists():
                    break
                time.sleep(0.05)
            receipt = json.loads((folder / 'receipt.json').read_bytes())
            self.assertEqual(receipt['session_id'], 'test-id')
            self.assertNotIn('text', receipt)
            choice = dict(input_event_id='wrong', current_goal='Confirm the receipt',
                          work_unit_id='live', criterion='Read the receipt',
                          boundary_ref='test-1', reason='Check this particular input')
            proposal = folder / 'selection.json'
            proposal.write_text(json.dumps(choice), encoding='utf8')
            time.sleep(0.8)
            self.assertFalse((folder / 'result.json').exists())
            choice.update(input_event_id=receipt['input_event_id'])
            proposal.write_text(json.dumps(choice), encoding='utf8')
            for _ in range(60):
                if (folder / 'result.json').exists():
                    break
                time.sleep(0.05)
            result = json.loads((folder / 'result.json').read_bytes())
            self.assertEqual(result['status'], 'ready')
            self.finish_turn()
            self.assertEqual(proc.wait(timeout=10), 0, proc.stdout.read())
        trace = self.traces()[-1]
        self.assertEqual(trace['status'], 'explicit')
        self.assertEqual(trace['input_event_id'], receipt['input_event_id'])
        self.assertEqual(trace['registration_sequence'], result['registration_sequence'])

    def test_receipt_stages_only_the_exact_open_input_then_preserves_its_identity(self):
        self.open_turn('test-id')
        before = self.path.read_bytes()
        receipt = json.loads(self.receipt())
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(receipt, json.loads(self.receipt()))
        self.assertEqual((receipt['platform'], receipt['session_id'], receipt['turn_id']),
                         ('aside', 'test-id', 'pending'))
        self.assertEqual(Path(receipt['ledger_root']), self.ledger)
        self.assertNotIn(QUESTION, str(receipt))
        self.assertEqual(self.traces(), [])
        with closing(sqlite3.connect(self.ledger / 'ghost-state.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM core_input_texts').fetchone()[0], 1)
        route = self.register_route(receipt)
        self.finish_turn()
        self.assertIn('open', self.receipt(ok=False))
        self.assertEqual(json.loads(self.sync())['recorded'], 3)
        earlier, second, trace = self.traces()
        self.assertIsNone(earlier['registration_sequence'])
        self.assertIsNone(second['registration_sequence'])
        self.assertEqual(trace['turn_id'], 'pending')
        self.assertEqual(trace['input_event_id'], receipt['input_event_id'])
        self.assertEqual(trace['registration_sequence'], route['registration_sequence'])
        self.assertEqual(trace['intent_at_delivery']['current_goal'], 'Answer the pending question')
        self.assertEqual(trace['request']['input_event_id'], receipt['input_event_id'])
        self.assertEqual((trace['request']['text'], trace['text']), (QUESTION, ANSWER))

    def test_receipt_does_not_guess_or_stage_ambiguous_and_invalid_open_turns(self):
        self.assertIn('open', self.receipt(ok=False))
        self.open_turn('test-id')
        self.open_turn('test-id', 'second')
        self.assertIn('open', self.receipt(ok=False))
        self.db.execute("DELETE FROM session_turns WHERE turn_id='second'")
        self.db.commit()
        for column, value in (('aborted_at', 42), ('turn_id', None), ('turn_id', 'turn-1'),
                              ('resume_attempts', 1), ('steering_messages', '[{}]'),
                              ('user_message', 'invalid'), ('user_message', '[{"role":"user","content":""}]'),
                              ('final_assistant_message', '[{}]')):
            with self.subTest(column=column, value=value):
                original, = self.db.execute(f"SELECT {column} FROM session_turns WHERE id=3").fetchone()
                self.db.execute(f"UPDATE session_turns SET {column}=? WHERE id=3", (value,))
                self.db.commit()
                self.assertIn('open', self.receipt(ok=False))
                self.db.execute(f"UPDATE session_turns SET {column}=? WHERE id=3", (original,))
                self.db.commit()
        self.assertIn('No unique supported task', self.receipt(session='elsewhere', ok=False))
        self.assertFalse(self.ledger.exists())

    def test_project_watch_excludes_baseline_and_automatically_pairs_only_new_eligible_tasks(self):
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute("INSERT INTO projects VALUES('other',?)", (str(self.home / 'other'),))
        self.db.execute("UPDATE sessions SET incognito=1 WHERE id='test-id'")
        self.db.commit()
        args = [sys.executable, '-B', str(self.script), '--profile', '0', '--watch-project', '--watch-seconds', '4']
        with subprocess.Popen(args, cwd=self.home, env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding='utf-8') as process:
            ready = process.stdout.readline()
            self.assertTrue(ready, process.stderr.read() if not ready else '')
            self.assertEqual(json.loads(ready)['watching'], 'project')
            self.db.execute("UPDATE sessions SET incognito=0 WHERE id='test-id'")
            self.turn('old-new', 'old-reply', commit=False)
            for session, project, private in [('private', 'project', 1), ('different', 'other', 0),
                                              ('new', 'project', 0), ('foreign-cwd', 'project', 0),
                                              ('conflict', 'project', 0)]:
                self.db.execute("""INSERT INTO sessions SELECT ?,?,cwd,trigger,NULL,NULL,0,?,0
                                FROM sessions WHERE id='test-id'""", (session, project, private))
                if session == 'foreign-cwd':
                    self.db.execute("UPDATE sessions SET cwd='elsewhere' WHERE id='foreign-cwd'")
                self.turn('done', 'done-reply', session=session, commit=False)
            self.turn('colliding', 'done-reply', session='conflict', commit=False)
            self.open_turn('new')
            event = json.loads(process.stdout.readline())
            self.assertEqual((event['session_id'], event['recorded']), ('new', 1))
            with closing(sqlite3.connect(self.ledger / 'ghost-state.sqlite3')) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM core_input_texts').fetchone()[0], 2)
            receipt = json.loads(self.receipt(session='new'))
            self.finish_turn()
            output, errors = process.communicate(timeout=8)
            self.assertEqual(process.returncode, 0, errors)
            self.assertIn('Conflicting native turn', errors)
            self.assertNotIn('never store this', ready + output + errors)
        rows = self.traces('new')
        self.assertEqual([t['turn_id'] for t in rows], ['done', 'pending'])
        self.assertEqual(rows[1]['request']['input_event_id'], receipt['input_event_id'])
        for session in ('test-id', 'different', 'private', 'foreign-cwd', 'conflict'):
            self.assertEqual(self.traces(session), [])

    def test_receipt_and_watch_options_require_explicit_bounded_selection(self):
        for args in (('--list', '--receipt'), ('--watch-project', '--receipt'), ('--session-id', 'test-id', '--watch',
                     '--receipt'), ('--list', '--watch-seconds', '1'), ('--watch-project', '--watch'),
                     ('--watch-project', '--watch-seconds', '0'), ('--watch-project', '--watch-seconds', 'nan')):
            self.cli(self.script, '--profile', '0', *args, ok=False)
        self.assertFalse(self.ledger.exists())

    def test_same_contents_different_turns_are_preserved_and_replays_are_inert(self):
        before = self.path.read_bytes()
        self.assertEqual(json.loads(self.cli(self.script, '--profile', '0', '--list')), ['test-id'])
        self.assertFalse(self.ledger.exists())
        with ThreadPoolExecutor(max_workers=3) as workers:
            runs = [workers.submit(self.sync) for _ in range(3)]
            results = [json.loads(run.result()) for run in runs]
        self.assertCountEqual([(r['recorded'], r['unchanged'], r['skipped']) for r in results],
                              [(2, 0, 0), (0, 2, 0), (0, 2, 0)])
        self.assertEqual(self.path.read_bytes(), before)
        rows = self.traces()
        self.assertEqual([r['turn_id'] for r in rows], ['turn-1', 'turn-2'])
        self.assertEqual([r['reply_event_id'] for r in rows], ['reply-1', 'reply-2'])
        self.assertEqual(len({r['reply_key'] for r in rows}), 2)
        self.assertEqual(len({r['request']['input_event_id'] for r in rows}), 2)
        for row in rows:
            self.assertEqual((row['request']['text'], row['text']), (QUESTION, ANSWER))
            self.assertEqual((row['kind'], row['status']), ('direct', 'host-turn'))
            self.assertEqual(row['observed_input_id'], row['request']['input_event_id'])
            self.assertIsNone(row['input_event_id'])
            self.assertIsNone(row['registration_sequence'])
            self.assertIsNone(row['intent_at_delivery'])
        self.assertNotIn('never store this', str(rows))
        self.assertEqual(json.loads(self.sync()), dict(session_id='test-id', recorded=0, unchanged=2, skipped=0))
        self.assertEqual(self.traces(), rows)
        self.cli(ROOT / 'scripts/project_adapters.py', 'uninstall', 'aside', '--project', str(self.project))
        self.assertFalse(self.script.exists())
        self.assertTrue((self.ledger / 'ghost-state.sqlite3').exists())

    def test_open_wal_session_imports_only_newly_completed_turns(self):
        self.db.execute('PRAGMA journal_mode=WAL')
        self.assertEqual(json.loads(self.sync())['recorded'], 2)
        earlier = self.traces()
        question = '\t👩‍💻 e\u0301\r\n질문  '
        parts = ('\n🙂 ', '\t答え', '\r\n  ')
        self.turn('turn-3', 'reply-3', question=question, parts=parts)
        self.db.execute("UPDATE session_turns SET finished_at=NULL WHERE turn_id='turn-3'")
        self.db.commit()
        self.db.execute("UPDATE session_turns SET finished_at=99 WHERE turn_id='turn-3'")
        self.assertEqual(json.loads(self.sync()), dict(session_id='test-id', recorded=0, unchanged=2, skipped=1))
        self.db.commit()
        self.assertEqual(json.loads(self.sync()), dict(session_id='test-id', recorded=1, unchanged=2, skipped=0))
        rows = self.traces()
        self.assertEqual(rows[:-1], earlier)
        self.assertEqual((rows[-1]['request']['text'], rows[-1]['text']), (question, ''.join(parts)))

    def test_selected_profile_and_exact_session_scope_reused_turn_ids(self):
        path = self.path.parent.parent / '7/state.db'
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as other:
            self.db.backup(other)
            other.execute("UPDATE sessions SET id='profile-7'")
            other.execute("UPDATE session_turns SET session_id='profile-7'")
            other.commit()
        self.db.execute("""INSERT INTO sessions SELECT 'test-id-2',project_id,cwd,trigger,NULL,NULL,0,0,0
                        FROM sessions WHERE id='test-id'""")
        self.turn('turn-1', 'reply-1', session='test-id-2', question='other task')
        self.assertEqual(json.loads(self.cli(self.script, '--profile', '7', '--list')), ['profile-7'])
        self.assertIn('No unique supported task', self.sync(profile='7', ok=False))
        self.assertIn('numeric profile', self.sync(profile='../0', ok=False))
        self.assertFalse(self.ledger.exists())
        self.assertEqual(json.loads(self.sync())['recorded'], 2)
        self.assertEqual(self.traces('test-id-2'), [])
        self.assertEqual(json.loads(self.sync(session='test-id-2'))['recorded'], 1)
        self.assertEqual([r['request']['text'] for r in self.traces('test-id-2')], ['other task'])
        self.assertEqual([r['request']['text'] for r in self.traces()], [QUESTION, QUESTION])

    def test_same_native_task_in_another_profile_cannot_append_to_this_archive(self):
        path = self.path.parent.parent / '7/state.db'
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as other:
            self.db.backup(other)
            other.execute("""UPDATE session_turns SET turn_id='other-'||id,
                final_assistant_message=json_set(final_assistant_message,'$[0].responseId','other-reply-'||id)""")
            other.commit()
        self.assertEqual(json.loads(self.sync())['recorded'], 2)
        original = self.traces()
        self.assertIn('profile', self.sync(profile='7', ok=False))
        self.assertEqual(self.traces(), original)
        self.assertEqual({row['source_profile'] for row in original}, {'0'})

    def test_invalid_sqlite_text_is_skipped_without_exposing_the_invalid_value(self):
        columns = ('user_message', 'final_assistant_message', 'steering_messages', 'turn_id',
                   'finished_at', 'aborted_at', 'resume_attempts')
        for index, name in enumerate(columns):
            self.turn(f'corrupt-{index}', f'corrupt-reply-{index}')
            self.db.execute(f"UPDATE session_turns SET {name}=CAST(? AS TEXT) WHERE turn_id=?",
                            (b'private-marker\xfe', f'corrupt-{index}'))
        self.turn('last', 'reply-last')
        result = subprocess.run([sys.executable, '-B', str(self.script), '--profile', '0',
                                 '--session-id', 'test-id'], cwd=self.home, env=self.env, capture_output=True)
        self.assertNotIn(b'private-marker', result.stderr + result.stdout)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout),
                         dict(session_id='test-id', recorded=3, unchanged=0, skipped=len(columns)))
        self.assertEqual([t['turn_id'] for t in self.traces()], ['turn-1', 'turn-2', 'last'])

    def test_incomplete_aborted_steered_resumed_and_ambiguous_are_skipped(self):
        user = dict(role='user', content=QUESTION)
        part = dict(type='text', text=ANSWER)
        final = dict(role='assistant', responseId='bad', stopReason='stop', content=[part])
        bad_inputs = ['[', '[]', json.dumps([user, user]), json.dumps([dict(user, truncated=True)]),
                      json.dumps([dict(user, content=' \t')]), json.dumps([dict(role='tool'), user]),
                      '[{"role":"system-message","role":"user","content":"ambiguous"}]']
        bad_replies = ['{}', json.dumps([final, final]), json.dumps([dict(final, truncated=True)]),
                       json.dumps([dict(final, stopReason='length')]), json.dumps([dict(final, responseId='')]),
                       json.dumps([dict(final, content=[part, dict(type='tool')])]),
                       json.dumps([dict(final, content=[dict(part, truncated=True)])])]
        cases = [('finished_at', None), ('finished_at', 'invalid'), ('finished_at', -1),
                 ('aborted_at', 1), ('resume_attempts', 1),
                 ('steering_messages', '[{}]'), ('steering_messages', 'null')]
        cases.extend(('user_message', value) for value in bad_inputs)
        cases.extend(('final_assistant_message', value) for value in bad_replies)
        for i, (column, value) in enumerate(cases):
            self.turn(f'bad-{i}', f'reply-bad-{i}')
            self.db.execute(f'UPDATE session_turns SET {column}=? WHERE turn_id=?', (value, f'bad-{i}'))
        self.db.commit()
        result = json.loads(self.sync())
        self.assertEqual([r['turn_id'] for r in self.traces()], ['turn-1', 'turn-2'])
        self.assertEqual((result['recorded'], result['skipped']), (2, len(cases)))

    def test_malformed_rows_do_not_block_other_completed_turns(self):
        self.turn('bad-input', 'reply-3', question='broken \ud800')
        self.turn('bad-output', 'reply-4', parts=('broken \udc00',))
        self.turn('too-deep', 'reply-5')
        self.db.execute("UPDATE session_turns SET user_message=? WHERE turn_id='too-deep'",
                        ('[' * 3000 + ']' * 3000,))
        self.turn('valid', 'reply-6')
        self.assertEqual(json.loads(self.sync()), dict(session_id='test-id', recorded=3, unchanged=0, skipped=3))
        self.assertEqual([r['turn_id'] for r in self.traces()], ['turn-1', 'turn-2', 'valid'])

    def test_wrong_project_private_session_and_automated_triggers_are_excluded(self):
        self.db.execute("INSERT INTO projects VALUES('other',?)", (str(self.home / 'other'),))
        cases = [('cwd', 'other'), ('project_id', 'other'), ('parent_id', 'another'), ('branched_from', 'task'),
                 ('incognito', 1), ('ephemeral', 1), ('detached_from_project', 1), ('trigger', '{}'),
                 ('trigger', '{"type":"user","source":"chat"}'), ('trigger', '{"type":"auto","source":"tasks-page"}'),
                 ('trigger', '{"type":"auto","type":"user","source":"tasks-page"}')]
        for i, (column, value) in enumerate(cases):
            self.db.execute("""INSERT INTO sessions SELECT ?, project_id,cwd,trigger,NULL,NULL,0,0,0
                            FROM sessions WHERE id='test-id'""", (f'bad-{i}',))
            self.db.execute(f'UPDATE sessions SET {column}=? WHERE id=?', (value, f'bad-{i}'))
        self.db.execute("UPDATE sessions SET incognito=1 WHERE id='test-id'")
        self.db.commit()
        self.assertIn('No unique supported task', self.sync(ok=False))
        self.assertEqual(json.loads(self.cli(self.script, '--profile', '0', '--list')), [])
        self.assertFalse(self.ledger.exists())

    def test_conflict_rolls_back_any_new_inputs(self):
        self.turn('turn-3', 'reply-1')
        self.assertIn('Conflicting native turn', self.sync(ok=False))
        with closing(sqlite3.connect(self.ledger / 'ghost-state.sqlite3')) as core:
            for table in ('core_reply_texts', 'core_input_texts', 'core_reply_origins'):
                self.assertEqual(core.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)

    def test_changed_ids_or_text_roll_back_new_turn_and_preserve_previous_traces(self):
        self.assertEqual(json.loads(self.sync())['recorded'], 2)
        earlier = self.traces()
        self.turn('turn-3', 'reply-3')
        self.db.execute("UPDATE session_turns SET id=0 WHERE turn_id='turn-3'")
        original = self.db.execute('SELECT turn_id,user_message,final_assistant_message FROM session_turns WHERE id=2').fetchone()
        for change in ("turn_id='other'", "user_message=json_set(user_message,'$[1].content','changed')",
                       "final_assistant_message=json_set(final_assistant_message,'$[0].responseId','other')",
                       "final_assistant_message=json_set(final_assistant_message,'$[0].content[0].text','changed')"):
            with self.subTest(change=change):
                self.db.execute(f'UPDATE session_turns SET {change} WHERE id=2')
                self.db.commit()
                self.assertIn('Conflicting native turn', self.sync(ok=False))
                self.assertEqual(self.traces(), earlier)
                self.db.execute('UPDATE session_turns SET turn_id=?,user_message=?,final_assistant_message=? WHERE id=2',
                                original)
        self.db.commit()
        self.assertEqual(json.loads(self.sync()), dict(session_id='test-id', recorded=1, unchanged=2, skipped=0))

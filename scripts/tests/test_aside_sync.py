"""Exercise the installed project adapter with a private fake Aside home."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
QUESTION = '  같은 내용 & <tag>\r\n다음 줄  '
ANSWER = '  답변\n완료  '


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
        return result.stdout

    def turn(self, turn, reply):
        prompt = [dict(role='system-message', content='never store this'), dict(role='user', content=QUESTION)]
        final = [dict(role='assistant', responseId=reply, stopReason='stop',
                      content=[dict(type='text', text=ANSWER)])]
        self.db.execute("""INSERT INTO session_turns VALUES(NULL,'test-id',?,?,?,42,NULL,0,'[]')""",
                        (turn, json.dumps(prompt), json.dumps(final)))
        self.db.commit()

    def sync(self, **options):
        self.db.commit()
        return self.cli(self.script, '--profile', '0', '--session-id', 'test-id', **options)

    def test_same_contents_different_turns_are_preserved_and_replays_are_inert(self):
        before = self.path.read_bytes()
        self.assertEqual(json.loads(self.cli(self.script, '--profile', '0', '--list')), ['test-id'])
        first = json.loads(self.sync())
        self.assertEqual(first['recorded'], 2)
        self.assertEqual(json.loads(self.sync())['recorded'], 0)
        self.assertEqual(self.path.read_bytes(), before)
        self.env.update(GHOST_ALICE_PLATFORM='aside', GHOST_ALICE_SESSION_ID='test-id')
        rows = json.loads(self.cli(self.project / '.agents/skills/_shared/completion_assessment.py', 'trace-replies'))
        self.assertEqual([r['turn_id'] for r in rows], ['turn-1', 'turn-2'])
        self.assertEqual(len({r['reply_key'] for r in rows}), 2)
        self.assertEqual(len({r['request']['input_event_id'] for r in rows}), 2)
        for row in rows:
            self.assertEqual((row['request']['text'], row['text']), (QUESTION, ANSWER))
            self.assertEqual((row['kind'], row['status']), ('direct', 'host-turn'))
            self.assertIsNone(row['input_event_id'])
        self.assertNotIn('never store this', str(rows))
        self.cli(ROOT / 'scripts/project_adapters.py', 'uninstall', 'aside', '--project', str(self.project))
        self.assertFalse(self.script.exists())
        self.assertTrue((self.ledger / 'ghost-state.sqlite3').exists())

    def test_incomplete_aborted_steered_resumed_and_ambiguous_are_skipped(self):
        for i, assignment in enumerate(('finished_at=NULL', 'aborted_at=1', 'resume_attempts=1',
                                        "steering_messages='[{}]'", "user_message='[]'",
                                        "final_assistant_message='{}'")):
            self.turn(f'bad-{i}', f'reply-bad-{i}')
            self.db.execute(f'UPDATE session_turns SET {assignment} WHERE turn_id=?', (f'bad-{i}',))
        result = json.loads(self.sync())
        self.assertEqual((result['recorded'], result['skipped']), (2, 6))

    def test_wrong_project_private_session_and_automated_triggers_are_excluded(self):
        for assignment in ("cwd='other'", "trigger='{}'", "parent_id='another'", 'incognito=1',
                           'ephemeral=1', 'detached_from_project=1'):
            self.db.execute(f'UPDATE sessions SET {assignment}')
            self.db.commit()
            self.assertEqual(json.loads(self.cli(self.script, '--profile', '0', '--list')), [])
            self.sync(ok=False)
            self.db.execute("""UPDATE sessions SET cwd=?, trigger=?, parent_id=NULL,
                            incognito=0,ephemeral=0,detached_from_project=0""",
                            (str(self.project), json.dumps(dict(type='user', source='tasks-page'))))
        self.assertFalse(self.ledger.exists())

    def test_conflict_rolls_back_any_new_inputs(self):
        self.turn('turn-3', 'reply-1')
        self.sync(ok=False)
        with closing(sqlite3.connect(self.ledger / 'ghost-state.sqlite3')) as core:
            for table in ('core_reply_texts', 'core_input_texts', 'core_reply_origins'):
                self.assertEqual(core.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)

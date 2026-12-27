"""Exercise the global Aside reader with synthetic tasks and an isolated ledger."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCHEMA = """
    CREATE TABLE projects(id TEXT PRIMARY KEY,workspace_path TEXT NOT NULL);
    CREATE TABLE sessions(id TEXT PRIMARY KEY,project_id TEXT,cwd TEXT NOT NULL,trigger TEXT,
        parent_id TEXT,branched_from TEXT,detached_from_project INTEGER DEFAULT 0,
        incognito INTEGER DEFAULT 0,ephemeral INTEGER DEFAULT 0,routine_id TEXT,channel_route_key TEXT,
        created_at INTEGER NOT NULL DEFAULT (unixepoch()));
    CREATE TABLE session_turns(id INTEGER PRIMARY KEY,session_id TEXT,turn_id TEXT,user_message TEXT,
        final_assistant_message TEXT,finished_at INTEGER,aborted_at INTEGER,
        resume_attempts INTEGER DEFAULT 0,steering_messages TEXT DEFAULT '[]');
"""
USER = '{"type":"user","source":"tasks-page"}'
PROMPT = '[{"role":"user","content":"private input text"}]'
REPLY = '[{"role":"assistant","responseId":"reply","stopReason":"stop","content":[{"type":"text","text":"ok"}]}]'


class AsideProfile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.ledger = self.home / 'isolated'
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(('CODEX_', 'GHOST_ALICE_'))}
        self.env.update(HOME=tmp.name, USERPROFILE=tmp.name, PYTHONUTF8='1',
                        GHOST_ALICE_GHOST_ROOT=str(self.home / '.ghost-alice'),
                        GHOST_ALICE_SESSION_INTENT_ROOT=str(self.ledger))
        adapters = self.home / '.ghost-alice/adapters'
        script = adapters / 'bin/aside_sync.py'
        script.parent.mkdir(parents=True)
        (adapters.parent / 'config.json').write_text(json.dumps({
            'install_locations': {'aside': {'ghost_root': str(adapters.parent), 'ledger_root': str(self.ledger)}}
        }), encoding='utf-8')
        shutil.copyfile(ROOT / 'platforms/aside/sync.py', script)
        for name in ('_shared', 'session-intent-analyzer/scripts'):
            shutil.copytree(ROOT / name, adapters / 'skills' / name,
                            ignore=shutil.ignore_patterns('tests', 'test_*', '__pycache__'))
        self.cmd = [sys.executable, '-B', str(script), '--profile', '0']
        self.path = self.home / '.aside/u/0/state.db'
        self.path.parent.mkdir(parents=True)
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.db.executemany('INSERT INTO projects VALUES(?,?)', [(p, str(self.home / p)) for p in ('a', 'b')])
        self.db.commit()

    def cli(self, *args, ok=True):
        result = subprocess.run([*self.cmd, *args], cwd=self.home, env=self.env, timeout=10,
                                capture_output=True, encoding='utf-8')
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertNotIn('private input text', result.stdout + result.stderr)
        return json.loads(result.stdout) if ok else result.stderr

    def task(self, name, project=None, *, db=None, pending=False):
        db = db or self.db
        db.execute('INSERT INTO sessions(id,project_id,cwd,trigger) VALUES(?,?,?,?)',
                   (name, project, str(self.home / (project or 'tasks')), USER))
        db.execute("""INSERT INTO session_turns(session_id,turn_id,user_message,final_assistant_message,finished_at)
                    VALUES(?, 'turn', ?, ?, ?)""", (name, PROMPT, None if pending else REPLY, None if pending else 42))

    def start(self, *args):
        proc = subprocess.Popen([*self.cmd, *args],
                                cwd=self.home, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                encoding='utf-8')
        self.addCleanup(proc.__exit__, None, None, None)
        self.addCleanup(proc.kill)
        return proc

    def watch(self, *args):
        proc = self.start('--watch-profile', '--watch-seconds', '6', *args)
        line = proc.stdout.readline()
        self.assertTrue(line, proc.stderr.read() if not line else '')
        ready = json.loads(line)
        self.assertEqual((ready['watching'], ready['profile']), ('profile', '0'))
        return proc

    def records(self):
        with closing(sqlite3.connect((self.ledger / 'ghost-state.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
            return db.execute("""SELECT session_id,json_extract(origin_json,'$.source_profile'),
                json_extract(origin_json,'$.observed_input_id') FROM core_reply_origins ORDER BY session_id""").fetchall()

    def test_check_accepts_additions_but_reports_missing_fields_without_side_effects(self):
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('ALTER TABLE sessions ADD COLUMN future_metadata TEXT')
        self.db.close()
        before = self.path.read_bytes()
        self.assertEqual(self.cli('--check-profile'), dict(profile='0', status='compatible'))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('ALTER TABLE sessions RENAME COLUMN incognito TO hidden')
            db.execute('ALTER TABLE session_turns DROP COLUMN steering_messages')
            error = self.cli('--check-profile', ok=False)
            self.assertIn('sessions.incognito', error)
            self.assertIn('session_turns.steering_messages', error)
            self.assertIn('sessions.incognito', self.cli('--all-projects', '--list', ok=False))
        self.assertFalse(self.ledger.exists())

    def test_listing_and_idle_watch_do_not_create_sidecars_when_aside_is_closed(self):
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.close()
        self.assertEqual(self.cli('--all-projects', '--list'), [])
        ready = self.cli('--watch-profile', '--watch-seconds', '0.1')
        self.assertEqual(ready['watching'], 'profile')
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertFalse(self.ledger.exists())

    def test_exact_watch_releases_a_closed_wal_database_and_follows_the_reopened_task(self):
        self.db.execute('PRAGMA journal_mode=WAL')
        self.task('selected', pending=True)
        self.task('other')
        self.db.commit()
        self.db.close()
        proc = self.start('--all-projects', '--session-id', 'selected', '--watch', '--watch-seconds', '1.5')
        pending = json.loads(proc.stdout.readline())
        self.assertEqual(pending['session_id'], 'selected')
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE session_turns SET finished_at=42,final_assistant_message=? WHERE session_id='selected'",
                       (REPLY,))
            db.commit()
            output, errors = proc.communicate(timeout=4)
        self.assertEqual(proc.returncode, 0, errors)
        self.assertEqual(json.loads(output)['recorded'], 1)
        self.assertEqual(self.records(), [('selected', '0', pending['input_event_id'])])

    def test_profile_selection_keeps_exact_task_and_all_exclusions(self):
        self.task('plain', pending=True)
        self.task('project-a', 'a')
        self.task('project-b', 'b')
        for index, (column, value) in enumerate([
                ('incognito', 1), ('ephemeral', 1), ('detached_from_project', 1), ('routine_id', 'job'),
                ('channel_route_key', 'bot'), ('parent_id', 'parent'), ('branched_from', 'branch'),
                ('trigger', '{"type":"auto","source":"tasks-page"}'), ('trigger', '{"type":"user","source":"chat"}'),
                ('trigger', '{"type":"auto","type":"user","source":"tasks-page"}'),
                ('cwd', 'relative'), ('project_id', 'missing'), ('project_id', 'b')]):
            self.task(f'skip-{index}', pending=True)
            self.db.execute(f'UPDATE sessions SET {column}=? WHERE id=?', (value, f'skip-{index}'))
        self.db.commit()
        before = self.path.read_bytes()
        self.assertEqual(self.cli('--all-projects', '--list'), ['plain', 'project-a', 'project-b'])
        self.assertIn('No unique supported task',
                      self.cli('--all-projects', '--session-id', 'skip-0', '--receipt', ok=False))
        self.assertFalse(self.ledger.exists())
        args = ('--all-projects', '--session-id', 'plain', '--receipt')
        receipt = self.cli(*args)
        self.assertEqual((receipt['session_id'], receipt['turn_id']), ('plain', 'turn'))
        self.assertEqual(receipt, self.cli(*args))
        self.assertEqual(self.path.read_bytes(), before)
        self.db.execute("UPDATE session_turns SET finished_at=42,final_assistant_message=? WHERE session_id='plain'",
                        (REPLY,))
        self.db.commit()
        self.assertEqual(self.cli(*args[:-1])['recorded'], 1)
        self.assertEqual(self.cli(*args[:-1])['unchanged'], 1)
        self.assertEqual(self.records(), [('plain', '0', receipt['input_event_id'])])

    def test_cross_profile_and_ambiguous_mode_combinations_fail_closed(self):
        for args in [('--profile', '7', '--check-profile'), ('--profile', '../0', '--watch-profile'),
                     ('--watch-profile', '--receipt'), ('--check-profile', '--watch-seconds', '5'),
                     ('--watch-profile', '--watch-seconds', 'inf'), ('--all-projects', '--watch-project'),
                     ('--watch-profile', '--lifetime-id', 'x'), ('--lifetime-file', 'file', '--list'),
                     ('--all-projects', '--session-id', 'id', '--watch', '--exchange', '--watch-seconds', '1')]:
            with self.subTest(args=args):
                self.cli(*args, ok=False)
        self.assertFalse((self.path.parent.parent / '7').exists())
        self.assertFalse(self.ledger.exists())

    def test_watch_pairs_new_tasks_only_and_survives_update_without_replaying_history(self):
        self.task('old', 'a')
        self.task('old-private')
        self.db.execute("UPDATE sessions SET incognito=1 WHERE id='old-private'")
        self.db.commit()
        lifetime = self.home / 'lifetime'
        lifetime.write_text('first\n', encoding='utf8')
        proc = self.watch('--lifetime-file', str(lifetime), '--lifetime-id', 'first')
        self.db.execute('BEGIN EXCLUSIVE')
        self.db.execute("UPDATE sessions SET incognito=0 WHERE id='old-private'")
        self.task('new-a', 'a')
        self.task('new-b', 'b')
        self.task('hidden')
        self.db.execute("UPDATE sessions SET incognito=1 WHERE id='hidden'")
        self.task('plain', pending=True)
        time.sleep(0.9)
        self.db.commit()
        events = [json.loads(proc.stdout.readline()) for _ in range(3)]
        self.assertCountEqual([event['session_id'] for event in events], ['new-a', 'new-b', 'plain'])
        pending = next(e for e in events if e['session_id'] == 'plain')
        self.db.close()
        # Simulate the update window when the old database is gone. Preserve an active task,
        # add a restored historical row and insert a new session at a reused, smaller rowid.
        self.path.rename(self.path.with_suffix('.bak'))
        time.sleep(0.7)
        updated = self.path.with_suffix('.new')
        with closing(sqlite3.connect(updated)) as db:
            db.executescript(SCHEMA)
            db.execute('ALTER TABLE session_turns ADD COLUMN new_version INTEGER')
            self.task('fresh', db=db)
            self.task('historical', db=db)
            db.execute("UPDATE sessions SET created_at=1 WHERE id='historical'")
            self.task('plain', db=db)
            db.commit()
        updated.rename(self.path)
        finished = [json.loads(proc.stdout.readline()) for _ in range(2)]
        self.assertCountEqual([event['session_id'] for event in finished], ['fresh', 'plain'])
        lifetime.write_text('second', encoding='utf8')
        output, errors = proc.communicate(timeout=2)
        self.assertEqual(proc.returncode, 0, errors)
        self.assertEqual(output, '')
        self.assertNotIn('private input text', errors)
        records = self.records()
        self.assertEqual([(r[0], r[1]) for r in records], [(s, '0') for s in ('fresh', 'new-a', 'new-b', 'plain')])
        self.assertEqual(records[-1][2], pending['input_event_id'])

    def test_lifetime_ends_while_database_is_unavailable(self):
        lifetime = self.home / 'lifetime'
        lifetime.write_text('active', encoding='utf8')
        proc = self.watch('--lifetime-file', str(lifetime), '--lifetime-id', 'active')
        self.db.close()
        self.path.unlink()
        lifetime.unlink()
        proc.communicate(timeout=2)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.ledger.exists())

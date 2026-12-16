"""Identity, optimistic input binding and atomic SQLite state and event commits.

Dependencies: Python 3.11+ standard library only.
"""
import importlib.util
from contextlib import closing, redirect_stdout
import io
import json
import os
import sqlite3
import stat
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from test_session_intent_ledger import authority_dump


MODULE = Path(__file__).with_name("session_intent_ledger.py")


def load_module():
    spec = importlib.util.spec_from_file_location("transaction_ledger", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.ledger = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.identity = dict(root=self.root, platform="codex", session_id="session-a")
        self.paths = self.ledger.session_paths(**self.identity)

    def test_input_text_uses_the_observation_sequence_and_not_the_later_delta(self):
        text = '  입력\n그대로  '
        for platform in ('codex', 'claude'):
            owner = dict(self.identity, platform=platform)
            self.ledger.record_turn(**owner, raw_input=text, intent_delta={'routing_summary': 'summary'})
            events = self.ledger.read_session_events(**owner)
            self.assertEqual([e['event'] for e in events], ['input-observed', 'intent-updated'])
            with self.ledger._read_connection(self.root) as connection:
                rows = connection.execute('SELECT input_event_id,input_text,event_sequence FROM core_input_texts '
                                          'WHERE platform=?', (platform,)).fetchall()
            self.assertEqual(rows, [(events[0]['event_id'], text, 1)])
            self.assertNotIn(text, json.dumps(events, ensure_ascii=False).replace('\\n', '\n'))
            self.assertEqual(events[0]['observed_at_microseconds'][:19], events[0]['ts'][:19])

    def test_text_insert_failure_preserves_the_previous_input_on_both_hosts(self):
        for platform in ('codex', 'claude'):
            with self.subTest(platform=platform):
                owner = dict(self.identity, platform=platform)
                self.ledger.record_turn(**owner, raw_input='first')
                before = self.ledger.read_session_state(**owner)
                events = self.ledger.read_session_events(**owner)
                with self.ledger.storage_transaction(self.root) as db:
                    db.execute("""CREATE TEMP TRIGGER fail_text BEFORE INSERT ON core_input_texts
                        BEGIN SELECT RAISE(ABORT, 'text interrupted'); END""")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'text interrupted'):
                        if platform == 'claude':
                            observation = self.ledger.build_input_observation(platform=platform, session_id='session-a',
                                                                             raw_input='next')
                            self.ledger.stage_native_input(**owner, raw_input='next', prompt_id='p', observation=observation,
                                                           transcript_boundary=None, transaction=db)
                        else:
                            self.ledger.record_turn(**owner, raw_input='next', transaction=db)
                self.assertEqual(self.ledger.read_session_state(**owner), before)
                self.assertEqual(self.ledger.read_session_events(**owner), events)
                with self.ledger._read_connection(self.root) as db:
                    self.assertEqual(db.execute('SELECT input_text FROM core_input_texts WHERE platform=?',
                                                (platform,)).fetchall(), [('first',)])

    def test_staging_error_rolls_back_even_when_an_outer_writer_recovers(self):
        owner = dict(self.identity, platform='claude')
        observation = self.ledger.build_input_observation(platform='claude', session_id='session-a', raw_input='A')
        with self.ledger.storage_transaction(self.root) as connection:
            connection.execute("""CREATE TEMP TRIGGER fail_queue BEFORE INSERT ON intent_events
                WHEN json_extract(NEW.event_json,'$.event')='native-input-staged'
                BEGIN SELECT RAISE(ABORT, 'queue interrupted'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'queue interrupted'):
                self.ledger.stage_native_input(**owner, raw_input='A', prompt_id='host', observation=observation,
                                               transcript_boundary=None, transaction=connection)
            for table in ('intent_events', 'core_input_texts', 'canonical_intakes'):
                self.assertEqual(connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)
        self.assertFalse(self.ledger.read_session_state(**owner))

    def write(self, **kwargs):
        return self.ledger.record_turn(**self.identity, **kwargs)

    def test_unrecorded_state_accepts_earlier_sessions_and_rejects_incomplete_entries(self):
        read = self.ledger._unrecorded_native_inputs
        self.assertEqual(read({}), [])
        for value in (None, {}, [None], [{'input_event_id': None}]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                read({'unrecorded_native_inputs': value})

    def test_open_deliveries_use_one_session_lookup_and_exclude_recorded_input_ids(self):
        access = self.ledger._shared_module('ledger_access')
        self.write(raw_input='already recorded')
        recorded = self.state()['latest_input_event_id']
        entries = [access.unrecorded_input('same', input_event_id=value) for value in (None, recorded, 'missing')]
        with self.ledger.storage_transaction(self.root) as db, patch.object(
                self.ledger, '_input_events', wraps=self.ledger._input_events) as lookup:
            self.assertEqual(self.ledger._open_unrecorded_inputs(db, 'codex', 'session-a', entries),
                             [entries[0], entries[2]])
            lookup.assert_called_once_with(db, 'codex', session_id='session-a', event_ids={recorded, 'missing'})
            self.assertEqual(self.ledger._open_unrecorded_inputs(db, 'codex', 'other', entries), entries)

    def test_recovered_entries_commit_once_with_the_input_and_roll_back_with_it(self):
        access = self.ledger._shared_module('ledger_access')
        first = access.unrecorded_input('one')
        second = access.unrecorded_input('two', input_event_id='other')
        observation = self.ledger.build_input_observation(platform='codex', session_id='session-a', raw_input='new')
        current = access.unrecorded_input('new', input_event_id=observation['input_event_id'])
        self.write(raw_input='new', observation=observation, unrecorded_inputs=[first, current, first])
        self.assertEqual(self.state()['unrecorded_native_inputs'], [first])
        with self.assertRaisesRegex(RuntimeError, 'abort'), self.ledger.storage_transaction(self.root) as db:
            self.write(raw_input='abort', transaction=db, unrecorded_inputs=[second])
            raise RuntimeError('abort')
        self.assertEqual(self.state()['unrecorded_native_inputs'], [first])
        self.assertEqual(len(self.events()), 1)
        self.write(raw_input='next', unrecorded_inputs=[second, current, first])
        self.assertEqual(self.state()['unrecorded_native_inputs'], [first, second])

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_a_state_write_keeps_the_mode_of_the_file_it_replaces(self):
        path = self.root / "state.json"
        self.ledger.write_json(path, {"revision": 1})
        os.chmod(path, 0o640)
        self.ledger.write_json(path, {"revision": 2})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"revision": 2})

    @unittest.skipIf(os.name == "nt", "Windows cannot flush a folder")
    def test_a_state_write_also_flushes_its_folder_entry(self):
        # A ledger state file survives a power loss under its new name, not only its new contents.
        flushed = []
        real_fsync = os.fsync

        def observe(descriptor):
            flushed.append(stat.S_ISDIR(os.fstat(descriptor).st_mode))
            return real_fsync(descriptor)

        with patch("os.fsync", side_effect=observe):
            self.ledger.write_json(self.root / "state.json", {"revision": 1})
        self.assertIn(True, flushed)

    def state(self):
        return self.ledger.read_session_state(**self.identity)

    def events(self):
        return self.ledger.read_session_events(**self.identity)

    def write_database_state(self, state, *, sync_revision=False):
        # Deliberately corrupt persisted payload for validation tests, without
        # asking the production writer to admit malformed state.
        with self.ledger.storage_transaction(self.root) as connection:
            if sync_revision:
                connection.execute("UPDATE sessions SET revision=?, state_json=? WHERE platform=? AND session_id=?",
                                   (state["ledger_revision"], json.dumps(state), "codex", "session-a"))
            else:
                connection.execute("UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?",
                                   (json.dumps(state), "codex", "session-a"))

    def database_dump(self):
        return authority_dump(self.ledger, self.root)

    def database_payload(self):
        with closing(sqlite3.connect(self.ledger.storage_database_path(self.root))) as connection:
            return connection.execute("SELECT revision,input_event_id,state_json FROM sessions WHERE platform=? AND session_id=?",
                                      ("codex", "session-a")).fetchone()

    def fail_trigger(self, name, clause):
        with self.ledger.storage_transaction(self.root) as connection:
            connection.execute(f"CREATE TRIGGER {name} {clause} BEGIN SELECT RAISE(ABORT, 'injected storage failure'); END")

    def remove_trigger(self, name):
        with self.ledger.storage_transaction(self.root) as connection:
            connection.execute(f"DROP TRIGGER {name}")

    def observed_id(self):
        rows = self.events()
        return [x["event_id"] for x in rows if x["event"] == "input-observed"][-1]

    def criterion(self):
        return self.state()["acceptance_criteria"][0]

    def setup_criterion(self):
        self.write(intent_delta={"acceptance_criteria": [
            {"id": "report", "summary": "Validate revision one", "source": "user-said"}]})

    def test_persisted_identity_mismatch_cannot_be_overwritten(self):
        for key, wrong in [("session_id", "other-session"), ("platform", "claude")]:
            with self.subTest(key=key):
                self.paths["dir"].mkdir(parents=True, exist_ok=True)
                bad = self.ledger.default_state("codex", "session-a")
                bad[key] = wrong
                self.ledger.write_json(self.paths["state"], bad)
                before = self.paths["state"].read_bytes()
                with self.assertRaisesRegex(ValueError, "identity"):
                    self.write(intent_delta={"current_goal": "must not replace"})
                self.assertEqual(self.paths["state"].read_bytes(), before)
                self.assertFalse(self.paths["events"].exists())

    def test_corrupt_and_headerless_state_cannot_be_reset_by_writer(self):
        self.paths["dir"].mkdir(parents=True)
        for value in ["{partial", "[]", '{"current_goal":"old"}']:
            with self.subTest(value=value):
                self.paths["state"].write_text(value)
                with self.assertRaises(ValueError):
                    self.write(intent_delta={"current_goal": "must not replace"})
                self.assertEqual(self.paths["state"].read_text(), value)

    def test_normalized_session_collision_is_rejected(self):
        self.write(intent_delta={"current_goal": "legitimate"})
        before = self.state()
        for unsafe in ["session/a", " session-a", ".session-a", "session-a" + "x" * 130]:
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                self.ledger.record_turn(root=self.root, platform="codex", session_id=unsafe)
        self.assertEqual(self.state(), before)

    def test_active_input_requires_explicit_expected_input(self):
        self.write(raw_input="first request")
        before = self.state()
        with self.assertRaisesRegex(ValueError, "expected.input"):
            self.write(intent_delta={"current_goal": "unbound"})
        self.assertEqual(self.state(), before)

    def test_a_write_that_names_an_earlier_recorded_input_succeeds_after_new_intake(self):
        self.write(raw_input="first request")
        old_id = self.observed_id()
        self.write(raw_input="revised request")
        new_id = self.observed_id()
        self.write(intent_delta={"current_goal": "old goal"}, expected_input_event_id=old_id)
        state = self.state()
        self.assertEqual((state["current_goal"], state["answered_input_event_id"]), ("old goal", old_id))
        self.assertEqual(state["latest_input_event_id"], new_id)
        self.write(intent_delta={"current_goal": "new goal"}, expected_input_event_id=new_id)
        state = self.state()
        self.assertEqual((state["current_goal"], state["answered_input_event_id"]), ("new goal", new_id))

    def test_a_stored_field_the_ledger_does_not_define_never_blocks_later_writes(self):
        self.write(raw_input="first request")
        state = self.state()
        state["undefined_field"] = {"value": 1}
        self.write_database_state(state)
        self.write(intent_delta={"current_goal": "next goal"}, expected_input_event_id=self.observed_id())
        self.assertEqual(self.state()["current_goal"], "next goal")
        self.assertNotIn("undefined_field", self.ledger.consumer_snapshot(self.state()))

    def test_a_criterion_field_the_ledger_does_not_define_never_blocks_later_writes(self):
        self.write(intent_delta={"acceptance_criteria": [
            {"id": "report", "summary": "Validate revision one", "source": "user-said"},
            {"id": "other", "summary": "Keep the other row", "source": "user-said"}]})
        state = self.state()
        for row in state["acceptance_criteria"]:
            row.update(status="met", met_completion_check_digest="a" * 64, met_at="2026-10-01T12:00:00Z")
        with self.ledger.storage_transaction(self.root) as connection:
            self.ledger._save_state(connection, state)
        self.write(intent_delta={"current_goal": "next goal"})
        self.assertEqual(self.state()["current_goal"], "next goal")
        self.write(intent_delta={"acceptance_criteria": [dict(self.criterion(), summary="Validate revision two")]})
        self.assertEqual(self.state()["acceptance_criteria"], [
            {"id": "report", "summary": "Validate revision two", "source": "user-said", "selectable": True},
            state["acceptance_criteria"][1]])

    def test_a_write_checks_the_stored_identity(self):
        self.write(raw_input="request")
        state = self.state()
        anchor = self.observed_id()
        state["platform"] = "claude"
        self.write_database_state(state)
        with self.assertRaisesRegex(ValueError, "identity"):
            self.write(intent_delta={"current_goal": "other goal"}, expected_input_event_id=anchor)

    def test_a_ledger_outside_the_owned_root_is_refused(self):
        owned = self.root / "owned"
        owned.mkdir()
        with patch.dict(os.environ, {"GHOST_ALICE_OWNED_ROOT": str(owned)}), \
                self.assertRaisesRegex(ValueError, "escape"):
            self.write(intent_delta={"current_goal": "outside"})
        self.assertFalse(self.ledger.storage_database_path(self.root).exists())

    def test_first_writes_from_parallel_threads_share_one_loaded_helper(self):
        self.write(intent_delta={"current_goal": "existing root"})
        script = (
            "import importlib.util, sys, threading\n"
            "spec = importlib.util.spec_from_file_location('ledger_under_test', sys.argv[1])\n"
            "ledger = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(ledger)\n"
            "errors = []\n"
            "def write(index):\n"
            "    try:\n"
            "        ledger.record_turn(root=ledger.Path(sys.argv[2]), platform='codex', session_id=f'thread-{index}')\n"
            "    except Exception as error:\n"
            "        errors.append(repr(error))\n"
            "threads = [threading.Thread(target=write, args=(index,)) for index in range(8)]\n"
            "for thread in threads:\n"
            "    thread.start()\n"
            "for thread in threads:\n"
            "    thread.join()\n"
            "sys.exit('\\n'.join(errors) or 0)\n")
        result = subprocess.run([sys.executable, "-B", "-c", script, str(MODULE), str(self.root)],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_expected_revision_rejects_a_lost_snapshot(self):
        self.write()
        self.write(intent_delta={"constraints": ["keep"]})
        with self.assertRaisesRegex(ValueError, "revision"):
            self.write(intent_delta={"constraints": ["stale"]}, expected_revision=1)
        self.assertEqual(self.state()["constraints"], ["keep"])

    def test_concurrent_subprocess_updates_lose_no_write(self):
        # A list update carries the complete current list, so each writer extends the list it read inside the
        # transaction. A writer that read a stale state would rebuild the list without the others' values.
        self.write()
        worker = '''import importlib.util, pathlib, sys, time
spec=importlib.util.spec_from_file_location("ledger", sys.argv[1])
m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
apply=m.apply_delta
def slow(state, delta):
    time.sleep(0.08)
    return apply(state, {"constraints": state.get("constraints", []) + delta["constraints"]})
m.apply_delta=slow
root=pathlib.Path(sys.argv[2])
(root / ("ready-" + sys.argv[3])).touch()
while not (root / "start").exists(): time.sleep(0.005)
m.record_turn(root=root, platform="codex", session_id="session-a", intent_delta={"constraints":[sys.argv[3]]})
'''
        processes = [subprocess.Popen([sys.executable, "-B", "-c", worker, str(MODULE), str(self.root), str(i)],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for i in range(8)]
        try:
            deadline = time.monotonic() + 15
            while len(list(self.root.glob("ready-*"))) != len(processes):
                if time.monotonic() > deadline:
                    self.fail("workers did not reach start barrier")
                time.sleep(0.01)
            (self.root / "start").touch()
            for process in processes:
                out, err = process.communicate(timeout=20)
                self.assertEqual(process.returncode, 0, out + err)
            self.assertEqual(set(self.state()["constraints"]), set(map(str, range(8))))
            self.assertEqual(self.state()["ledger_revision"], 9)
            self.assertEqual(len(self.events()), 9)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate()

    def test_atomic_reader_never_sees_partial_state(self):
        self.write()
        failures, reads = [], []
        finished = threading.Event()
        def reader():
            while not finished.is_set():
                try:
                    value = self.state()
                    reads.append(value["session_id"])
                except Exception as exc:
                    failures.append(type(exc).__name__)
        thread = threading.Thread(target=reader)
        thread.start()
        try:
            for i in range(12):
                self.write(intent_delta={"current_goal": str(i) + "x" * 500000})
        finally:
            finished.set()
            thread.join(timeout=5)
        self.assertTrue(reads)
        self.assertEqual(failures, [])

    def test_semantic_history_records_corrections_as_digests_without_raw_fields(self):
        self.write(raw_input="RAW_USER_PROMPT", intent_delta={"current_goal": "Inspect configuration"})
        anchor = self.observed_id()
        self.write(expected_input_event_id=anchor, intent_delta={
            "current_goal": "Repair the diagnosed configuration",
            "latest_scope": {"allowed": ["configuration"], "prohibited": ["publish"], "raw_prompt": "RAW_SCOPE"},
            "decisions": [{"id": "repair", "summary": "Repair authorized", "tool_output": "RAW_TOOL_OUTPUT"}],
        })
        rows = self.events()
        changes = rows[-1]["semantic_changes"]
        digest = self.ledger.json_digest
        # History keeps digests of the allowlisted projection.
        self.assertEqual(set(changes), {"current_goal", "latest_scope", "decisions"})
        self.assertEqual(changes["current_goal"], {"before_digest": digest("Inspect configuration"),
                                                   "after_digest": digest("Repair the diagnosed configuration")})
        self.assertEqual(changes["latest_scope"]["after_digest"],
                         digest({"allowed": ["configuration"], "prohibited": ["publish"]}))
        self.assertEqual(changes["decisions"]["after_digest"],
                         digest([{"id": "repair", "summary": "Repair authorized", "superseded": False}]))
        self.assertEqual(rows[-1]["input_event_id"], anchor)
        self.assertEqual(rows[-1]["ledger_revision"], 3)
        for raw in ("RAW_USER_PROMPT", "RAW_SCOPE", "RAW_TOOL_OUTPUT"):
            self.assertNotIn(raw, json.dumps(self.events()))

    def test_failed_event_insert_rolls_back_state_and_retry_does_not_duplicate_feedback(self):
        self.write()
        before = self.state(), self.events()
        delta = {"conduct_feedback": [{"id": "scope", "summary": "Preserve the approved scope", "source": "user-said"}]}
        self.fail_trigger("fail_event", "BEFORE INSERT ON intent_events")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected storage failure"):
            self.write(intent_delta=delta, expected_revision=1)
        self.assertEqual((self.state(), self.events()), before)
        self.remove_trigger("fail_event")
        self.write(intent_delta=delta, expected_revision=1)
        self.assertEqual(self.state()["ledger_revision"], 2)
        self.assertEqual(self.state()["conduct_feedback"][0]["occurrence_count"], 1)
        self.assertEqual(len(self.events()), 2)
        with self.assertRaisesRegex(ValueError, "revision"):
            self.write(intent_delta=delta, expected_revision=1)
        self.assertEqual(self.state()["conduct_feedback"][0]["occurrence_count"], 1)
        self.assertEqual(len(self.events()), 2)

    def test_failure_after_event_insert_rolls_back_and_retry_keeps_one_event(self):
        self.write()
        before = self.state(), self.events()
        self.fail_trigger("fail_after_event", "AFTER INSERT ON intent_events")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected storage failure"):
            self.write(intent_delta={"constraints": ["preserved"]})
        self.assertEqual((self.state(), self.events()), before)
        self.remove_trigger("fail_after_event")
        self.write(expected_revision=1, intent_delta={"constraints": ["preserved"]})
        self.assertEqual(self.state()["constraints"], ["preserved"])
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(self.ledger.read_session_state(**self.identity), self.state())
        self.assertEqual(len(self.events()), 2)

    def test_failed_state_update_retains_previous_state_and_audit(self):
        self.write()
        before = self.state(), self.events()
        self.fail_trigger("fail_state", "BEFORE UPDATE ON sessions")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected storage failure"):
            self.write(intent_delta={"current_goal": "not committed"})
        self.assertEqual((self.state(), self.events()), before)

    def test_read_only_snapshot_never_creates_runtime_files(self):
        self.assertEqual(self.ledger.read_session_state(**self.identity, recover_audit=False).get("ledger_revision", 0), 0)
        self.assertEqual(list(self.root.rglob("*")), [])

    def test_legacy_valid_header_import_needs_a_named_input_and_its_copied_input_cannot_bind_a_write(self):
        self.write(raw_input="legacy input")
        anchor = self.observed_id()
        legacy = self.state()
        original_events = self.events()
        self.root = self.root / "legacy-import"
        self.identity["root"] = self.root
        self.paths = self.ledger.session_paths(**self.identity)
        for key in ("ledger_revision", "latest_input_event_id", "latest_input_digest", "latest_input_char_count"):
            legacy.pop(key)
        self.ledger.write_json(self.paths["state"], legacy)
        self.paths["events"].write_text("".join(json.dumps(row) + "\n" for row in original_events))
        with self.assertRaisesRegex(ValueError, "expected.input"):
            self.write(intent_delta={"current_goal": "unbound"})
        before = self.state()
        with self.assertRaisesRegex(ValueError, "unrecorded input"):
            self.write(expected_input_event_id=anchor, intent_delta={"current_goal": "bound"})
        self.assertEqual(self.state(), before)

    def test_one_legacy_import_reader_serves_the_writer_and_the_import_check(self):
        self.write(raw_input="legacy input")
        legacy = self.state()
        original_events = self.events()
        self.root = self.root / "legacy-import"
        self.identity["root"] = self.root
        self.paths = self.ledger.session_paths(**self.identity)
        legacy["pending_audit_event"] = dict(original_events[-1], platform="claude")
        self.ledger.write_json(self.paths["state"], legacy)
        self.paths["events"].write_text("".join(json.dumps(row) + "\n" for row in original_events))
        state, events, mismatch = self.ledger._legacy_import(self.paths, "codex", "session-a")
        self.assertEqual(mismatch, "pending ledger audit is invalid")
        self.assertEqual(events, original_events)
        self.assertNotIn("pending_audit_event", state)
        with self.assertRaises(ValueError) as caught:
            with self.ledger.storage_transaction(self.root) as connection:
                self.ledger._load_state_for_update(connection, self.paths, "codex", "session-a")
        self.assertEqual(str(caught.exception), "pending ledger audit is invalid")
        legacy["pending_audit_event"] = dict(original_events[-1], ledger_revision=legacy["ledger_revision"],
                                             mutation_id="pending-mutation")
        self.ledger.write_json(self.paths["state"], legacy)
        state, events, mismatch = self.ledger._legacy_import(self.paths, "codex", "session-a")
        self.assertIsNone(mismatch)
        self.assertEqual(events[-1]["mutation_id"], "pending-mutation")
        self.assertEqual(len(events), len(original_events) + 1)

    def test_an_import_that_also_attested_an_unread_file_keeps_its_event_count(self):
        self.write(raw_input="legacy input")
        legacy = self.state()
        original_events = self.events()
        self.root = self.root / "legacy-import"
        self.identity["root"] = self.root
        self.paths = self.ledger.session_paths(**self.identity)
        for key in ("ledger_revision", "latest_input_event_id", "latest_input_digest", "latest_input_char_count"):
            legacy.pop(key)
        self.ledger.write_json(self.paths["state"], legacy)
        self.paths["events"].write_text("".join(json.dumps(row) + "\n" for row in original_events))
        self.ledger.migrate_session(**self.identity)
        with self.ledger.storage_transaction(self.root) as connection:
            state = self.ledger._stored_state(connection, "codex", "session-a")
            count = self.ledger._imported_event_count(connection, self.root, state)
            # The import record also carries the digest of a file the ledger does not read.
            (raw,) = connection.execute("SELECT sources_json FROM legacy_migrations WHERE platform=? AND session_id=?",
                                        ("codex", "session-a")).fetchone()
            sources = dict(json.loads(raw), unread_file="0" * 64)
            connection.execute("UPDATE legacy_migrations SET sources_json=? WHERE platform=? AND session_id=?",
                               (json.dumps(sources, sort_keys=True), "codex", "session-a"))
            self.assertEqual(self.ledger._imported_event_count(connection, self.root, state), count)
        self.assertEqual(count, len(original_events))

    def test_an_import_that_attested_only_an_unread_file_counts_no_imported_events(self):
        self.write(raw_input="current input")
        self.assertFalse(self.paths["state"].exists() or self.paths["events"].exists())
        with self.ledger.storage_transaction(self.root) as connection:
            state = self.ledger._stored_state(connection, "codex", "session-a")
            connection.execute("INSERT INTO legacy_migrations VALUES(?,?,?,?)",
                               ("codex", "session-a", json.dumps({"unread_file": "0" * 64}), self.ledger.utc_now()))
            self.assertEqual(self.ledger._imported_event_count(connection, self.root, state), 0)
            # A state or events file that appears after the import leaves the count unknown.
            self.paths["events"].parent.mkdir(parents=True, exist_ok=True)
            self.paths["events"].write_text("")
            self.assertIsNone(self.ledger._imported_event_count(connection, self.root, state))

    def test_delayed_subprocess_write_binds_its_earlier_input_after_new_intake(self):
        self.write(raw_input="first input")
        old = self.observed_id()
        worker = '''import importlib.util, pathlib, sys, time
spec=importlib.util.spec_from_file_location("ledger", sys.argv[1])
m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
root=pathlib.Path(sys.argv[2]); (root / "ready").touch()
while not (root / "release").exists(): time.sleep(0.005)
m.record_turn(root=root, platform="codex", session_id="session-a", expected_input_event_id=sys.argv[3], intent_delta={"current_goal":"DELAYED"})
'''
        process = subprocess.Popen([sys.executable, "-B", "-c", worker, str(MODULE), str(self.root), old],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 15
            while not (self.root / "ready").exists():
                if time.monotonic() > deadline:
                    self.fail("worker did not capture its earlier-input operation")
                time.sleep(0.01)
            self.write(raw_input="replacement input")
            replacement = self.observed_id()
            (self.root / "release").touch()
            out, err = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, err)
            state = self.state()
            self.assertEqual((state["current_goal"], state["answered_input_event_id"]), ("DELAYED", old))
            self.assertEqual(state["latest_input_event_id"], replacement)
            self.assertEqual(state["ledger_revision"], 3)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

    def test_attached_raw_input_cannot_bypass_semantic_cas(self):
        self.write(raw_input="current request")
        with self.assertRaisesRegex(ValueError, "expected.input"):
            self.write(raw_input="replayed request", intent_delta={"current_goal": "unbound"})
        self.assertEqual(self.state()["ledger_revision"], 1)

    def test_legacy_strict_reads_do_not_invent_changing_timestamps(self):
        self.ledger.write_json(self.paths["state"], {
            "schema_version": self.ledger.SCHEMA_VERSION, "platform": "codex", "session_id": "session-a"})
        with patch.object(self.ledger, "utc_now", return_value="2026-01-01T00:00:00Z"):
            first = self.ledger.read_session_state(**self.identity, recover_audit=False)
        with patch.object(self.ledger, "utc_now", return_value="2026-01-01T00:00:01Z"):
            second = self.ledger.read_session_state(**self.identity, recover_audit=False)
        self.assertEqual(first, second)
        self.assertEqual(first.get("created_at", ""), "")
        self.assertEqual(first.get("updated_at", ""), "")

    def test_discovery_failure_rolls_back_state_event_and_discovery_together(self):
        self.write()
        before = self.state(), self.events(), self.ledger.read_current_session_pointer(self.root, "codex")
        self.fail_trigger("fail_discovery", "BEFORE UPDATE ON session_discovery")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected storage failure"):
            self.write(expected_revision=1, intent_delta={"current_goal": "committed"})
        self.assertEqual((self.state(), self.events(), self.ledger.read_current_session_pointer(self.root, "codex")), before)
        self.remove_trigger("fail_discovery")
        self.write(expected_revision=1, intent_delta={"current_goal": "committed"})
        self.assertEqual(self.state()["current_goal"], "committed")
        self.assertEqual(self.state()["ledger_revision"], 2)
        self.assertEqual(len(self.events()), 2)

    def test_consumer_snapshot_exposes_persisted_cas_coordinates(self):
        self.write(raw_input="active request")
        snapshot = self.ledger.consumer_snapshot(self.paths["state"])
        self.assertEqual(snapshot["platform"], "codex")
        self.assertEqual(snapshot["session_id"], "session-a")
        self.assertEqual(snapshot["ledger_revision"], 1)
        self.assertEqual(snapshot["latest_input_event_id"], self.observed_id())
        self.write(expected_input_event_id=snapshot["latest_input_event_id"],
                   expected_revision=snapshot["ledger_revision"], intent_delta={"current_goal": "bound"})

    def test_snapshot_missing_legacy_metadata_is_unknown_not_bootstrap_anchor(self):
        self.ledger.write_json(self.paths["state"], {"current_goal": "legacy readable goal"})
        with self.assertRaises(ValueError):
            self.ledger.read_session_state(**self.identity)
        snapshot = self.ledger.consumer_snapshot(json.loads(self.paths["state"].read_text()))
        self.assertEqual(snapshot["current_goal"], "legacy readable goal")
        for key in ("platform", "session_id", "ledger_revision", "latest_input_event_id"):
            self.assertIsNone(snapshot[key])
        self.assertEqual(snapshot["constraints"], [])

    def test_custom_observation_count_requires_exact_nonnegative_integer(self):
        self.write(raw_input="original input")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        observation = self.ledger.build_input_observation(platform="codex", session_id="session-a", raw_input="x")
        for count in (True, False, 1.0, -1, "1", None, 2, 2 ** 53):
            with self.subTest(count=count), self.assertRaises(ValueError):
                self.write(raw_input="x", observation=dict(observation, input_char_count=count))
            self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_invalid_observation_does_not_even_import_pending_legacy_audit(self):
        pending = self.ledger.default_state("codex", "session-a")
        pending["ledger_revision"] = 1
        pending["pending_audit_event"] = {"platform": "codex", "session_id": "session-a", "ledger_revision": 1,
                                          "mutation_id": "pending-legacy", "event": "intent-updated"}
        self.ledger.write_json(self.paths["state"], pending)
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        observation = self.ledger.build_input_observation(platform="codex", session_id="session-a", raw_input="x")
        with self.assertRaises(ValueError):
            self.write(raw_input="x", observation=dict(observation, input_char_count=-1))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        self.assertFalse(self.ledger.storage_database_path(self.root).exists())

    def test_persisted_anchor_number_schema_rejects_unsafe_values(self):
        self.write(raw_input="original input")
        valid = self.state()
        for key in ("latest_input_char_count", "ledger_revision"):
            for value in (True, False, -1, 1.5, "1", None, 2 ** 53):
                with self.subTest(key=key, value=value):
                    self.write_database_state(dict(valid, **{key: value}))
                    before = self.database_dump()
                    with self.assertRaises(ValueError):
                        self.ledger.read_session_state(**self.identity, recover_audit=False)
                    with self.assertRaises(ValueError):
                        self.write(raw_input="replacement")
                    self.assertEqual(before, self.database_dump())

    def test_partial_database_anchor_cannot_be_treated_as_legacy(self):
        self.write(raw_input="original input")
        valid = self.state()
        for key in ("latest_input_char_count", "latest_input_event_id", "latest_input_digest", "ledger_revision"):
            with self.subTest(key=key):
                partial = dict(valid)
                partial.pop(key)
                self.write_database_state(partial)
                before = self.database_payload()
                with self.assertRaises(ValueError):
                    self.ledger.read_session_state(**self.identity, recover_audit=False)
                self.assertEqual(self.database_payload(), before)

    def test_partial_new_legacy_anchor_cannot_be_migrated_as_legacy(self):
        valid = self.ledger.default_state("codex", "session-a")
        for key in ("latest_input_char_count", "latest_input_event_id", "latest_input_digest", "ledger_revision"):
            with self.subTest(key=key):
                partial = dict(valid)
                partial.pop(key)
                self.ledger.write_json(self.paths["state"], partial)
                before = self.paths["state"].read_bytes()
                with self.assertRaises(ValueError):
                    self.ledger.migrate_session(**self.identity)
                self.assertEqual(self.paths["state"].read_bytes(), before)
                with closing(sqlite3.connect(self.ledger.storage_database_path(self.root))) as connection:
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)

    def test_legacy_anchor_number_schema_rejects_unsafe_values(self):
        valid = self.ledger.default_state("codex", "session-a")
        for key in ("latest_input_char_count", "ledger_revision"):
            for value in (True, False, -1, 1.5, "1", None, 2 ** 53):
                with self.subTest(key=key, value=value):
                    self.ledger.write_json(self.paths["state"], dict(valid, **{key: value}))
                    before = self.paths["state"].read_bytes()
                    with self.assertRaises(ValueError):
                        self.ledger.migrate_session(**self.identity)
                    self.assertEqual(self.paths["state"].read_bytes(), before)
                    with closing(sqlite3.connect(self.ledger.storage_database_path(self.root))) as connection:
                        self.assertEqual(connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)

    def test_revision_cannot_increment_outside_shared_json_integer_range(self):
        self.write()
        state = self.state()
        state["ledger_revision"] = 2 ** 53 - 1
        self.write_database_state(state, sync_revision=True)
        self.assertEqual(self.ledger.read_session_state(**self.identity, recover_audit=False)["ledger_revision"], 2 ** 53 - 1)
        before = self.database_dump()
        with self.assertRaisesRegex(ValueError, "revision"):
            self.write(expected_revision=2 ** 53 - 1, intent_delta={"current_goal": "overflow"})
        self.assertEqual(before, self.database_dump())


class CopiedInputTests(unittest.TestCase):
    """Inputs of a session whose events Core code copied from the files of an earlier release."""

    PLATFORMS = ("codex", "claude")
    SESSION = "session-a"
    TRANSPORT = "1" * 32

    def setUp(self):
        self.ledger = load_module()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def fingerprint(self, text):
        return dict(input_digest=self.ledger.text_digest(text), input_char_count=len(text))

    def event(self, platform, name, **fields):
        return dict(fields, event=name, platform=platform, session_id=self.SESSION)

    def observed(self, platform, text, **fields):
        """The input event of a text; the test's input IDs are the texts themselves."""
        return self.event(platform, "input-observed", event_id=text, input_event_id=text, **self.fingerprint(text), **fields)

    def staged_input(self, staged_sequence):
        """The staging event of an earlier release and the input event that a later release recorded for it."""
        fields = dict(self.fingerprint("staged text"), transport_observation_id=self.TRANSPORT)
        event_id = self.ledger._staged_input_ids("claude", self.SESSION, self.TRANSPORT)["staged-input-recorded"]
        return (self.event("claude", "native-input-staged", ts="2026-01-01T00:00:00Z", **fields),
                self.event("claude", "staged-input-recorded", ts="2026-01-01T00:00:00Z", event_id=event_id,
                           input_event_id=event_id, staged_sequence=staged_sequence, **fields))

    def write_files(self, platform, events, **state):
        """Write a session's files as an earlier release left them; return the session's coordinates."""
        coordinates = dict(root=self.root / platform, platform=platform, session_id=self.SESSION)
        paths = self.ledger.session_paths(**coordinates)
        current = [event for event in events if event["event"] == "input-observed"][-1:]
        anchor = {"latest_" + key: event[key] for event in current
                  for key in ("input_event_id", "input_digest", "input_char_count")}
        self.ledger.write_json(paths["state"], dict(self.ledger.default_state(platform, self.SESSION), **anchor, **state))
        paths["events"].write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        return coordinates

    def copied(self, platform, *events):
        coordinates = self.write_files(platform, events)
        self.ledger.migrate_session(**coordinates)
        return coordinates

    def without_count(self, coordinates):
        """Leave the session as an earlier release copied it: the number of the copied events is unknown."""
        with self.ledger.storage_transaction(coordinates["root"]) as connection:
            self.assertEqual(connection.execute("DELETE FROM legacy_import_counts").rowcount, 1)

    def append(self, coordinates, event):
        """Append an event after the copied ones; return its sequence."""
        owner = coordinates["platform"], coordinates["session_id"]
        with self.ledger.storage_transaction(coordinates["root"]) as connection:
            sequence = self.ledger._next_event_sequence(connection, *owner)
            self.ledger._append_event(connection, *owner, event, sequence)
        return sequence

    def make_current(self, coordinates, event):
        with self.ledger.storage_transaction(coordinates["root"]) as connection:
            state = self.ledger._stored_state(connection, coordinates["platform"], coordinates["session_id"])
            self.ledger._make_staged_input_current(connection, state, event)

    def counts(self, coordinates):
        with closing(sqlite3.connect(self.ledger.storage_database_path(coordinates["root"]))) as connection:
            return connection.execute("SELECT * FROM legacy_import_counts").fetchall()

    def recorded(self, coordinates, event_id):
        """What the ledger holds of an input, read without a write transaction."""
        with self.ledger._read_connection(coordinates["root"]) as connection:
            state = self.ledger._stored_state(connection, coordinates["platform"], coordinates["session_id"])
            return self.ledger._recorded_input(connection, state, event_id)

    def record_turn(self, coordinates, text):
        """Record an input with record_turn; return its ID."""
        self.ledger.record_turn(**coordinates, raw_input=text)
        state = self.ledger.read_session_state(**coordinates)
        self.assertEqual(state["latest_input_digest"], self.ledger.text_digest(text))
        return state["latest_input_event_id"]

    def test_import_restores_last_model_revision_from_pre_upgrade_events(self):
        events = [self.observed("codex", "first", ledger_revision=1),
                  self.event("codex", "intent-updated", input_event_id="first", ledger_revision=2),
                  self.observed("codex", "later", ledger_revision=3)]
        coordinates = self.write_files("codex", events, ledger_revision=3)
        path = self.ledger.session_paths(**coordinates)["state"]
        old = json.loads(path.read_text(encoding="utf-8"))
        del old["non_input_revision"]
        del old["answered_input_event_id"]
        self.ledger.write_json(path, old)
        self.ledger.migrate_session(**coordinates)
        fresh = self.record_turn(coordinates, "new")
        with self.assertRaisesRegex(ValueError, "stale ledger revision"):
            self.ledger.record_turn(**coordinates, expected_revision=1, expected_input_event_id=fresh,
                                    intent_delta={"current_goal": "stale"})
        self.ledger.record_turn(**coordinates, expected_revision=2, expected_input_event_id=fresh,
                                intent_delta={"current_goal": "valid"})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), old)

    def test_import_does_not_select_an_answer_from_the_exporting_ledger(self):
        source = dict(root=self.root / "source", platform="claude", session_id=self.SESSION)
        self.ledger.record_turn(**source, raw_input="old", intent_delta={"current_goal": "old"})
        destination = dict(source, root=self.root / "destination")
        self.ledger.export_session(**source, destination=destination["root"])
        self.ledger.migrate_session(**destination)
        fresh = self.record_turn(destination, "new")
        state = self.ledger.read_session_state(**destination)
        self.assertEqual(self.ledger.intent_reference(state)["answered_input_event_id"], "")
        self.assertEqual(self.ledger.read_response_selection(**destination).state["canonical_input_event_id"], fresh)
        self.assertEqual(state["current_goal"], "old")

    def test_the_number_of_copied_events_is_recorded(self):
        for platform in self.PLATFORMS:
            with self.subTest(platform=platform):
                coordinates = self.copied(platform, self.observed(platform, "copied"), self.event(platform, "intent-updated"))
                self.assertEqual(self.counts(coordinates), [(platform, self.SESSION, 2)])
                self.record_turn(coordinates, "later")
                self.ledger.record_turn(**dict(coordinates, session_id="session-without-files"), raw_input="first")
                self.assertEqual(self.counts(coordinates), [(platform, self.SESSION, 2)])

    def test_a_pending_event_of_the_copied_files_counts(self):
        pending = self.event("codex", "intent-updated", ledger_revision=0, mutation_id="pending")
        coordinates = self.write_files("codex", [self.observed("codex", "copied")], pending_audit_event=pending)
        self.ledger.migrate_session(**coordinates)
        self.assertEqual(self.counts(coordinates), [("codex", self.SESSION, 2)])

    def test_a_copied_input_is_not_recorded_and_an_input_after_the_copy_is(self):
        for platform in self.PLATFORMS:
            with self.subTest(platform=platform):
                coordinates = self.copied(platform, self.observed(
                    platform, "copied", observed_at_microseconds="2026-01-01T00:00:00.000001Z"))
                self.assertIsNone(self.recorded(coordinates, "copied"))
                later = self.record_turn(coordinates, "later")
                self.assertEqual(self.recorded(coordinates, later), (2, *self.fingerprint("later").values(), 2))
                self.assertIsNone(self.recorded(coordinates, "copied"))

    def test_a_copied_staged_input_is_recorded_when_this_session_makes_it_current(self):
        staged, event = self.staged_input(1)
        made_current = self.event("claude", "staged-input-made-current", input_event_id=event["event_id"],
                                  transport_observation_id=self.TRANSPORT)
        for name, events in {"not designated": (staged, event), "designated": (staged, event, made_current)}.items():
            with self.subTest(copied=name):
                self.setUp()
                coordinates = self.copied("claude", *events)
                self.assertIsNone(self.recorded(coordinates, event["event_id"]))
                self.make_current(coordinates, event)
                self.assertEqual(self.recorded(coordinates, event["event_id"]),
                                 (1, *self.fingerprint("staged text").values(), 2))

    def test_the_copied_files_decide_nothing_after_the_copy(self):
        for platform in self.PLATFORMS:
            coordinates = self.copied(platform, self.observed(platform, "copied"))
            later = self.record_turn(coordinates, "later")
            expected = (2, *self.fingerprint("later").values(), 2)
            paths = self.ledger.session_paths(**coordinates)

            def check(files):
                with self.subTest(platform=platform, files=files):
                    self.assertEqual(self.recorded(coordinates, later), expected)
                    self.assertIsNone(self.recorded(coordinates, "copied"))

            with patch.object(Path, "open", side_effect=PermissionError("denied")):
                check("unreadable")
            paths["events"].write_text("changed\n", encoding="utf-8")
            check("changed")
            paths["state"].unlink()
            paths["events"].unlink()
            check("deleted")

    def test_without_the_number_of_copied_events_only_inputs_that_show_their_origin_are_recorded(self):
        for platform in self.PLATFORMS:
            with self.subTest(platform=platform):
                coordinates = self.copied(platform, self.observed(platform, "copied"))
                self.without_count(coordinates)
                owner = platform, self.SESSION
                earlier = self.append(coordinates, self.observed(platform, "earlier"))
                timed = self.append(coordinates, self.observed(
                    platform, "timed", observed_at_microseconds="2026-01-01T00:00:00.000001Z"))
                current = self.append(coordinates, self.observed(platform, "current"))
                with self.ledger.storage_transaction(coordinates["root"]) as connection:
                    connection.execute("INSERT INTO canonical_intakes VALUES(?,?,?,?,?,?)",
                                       (*owner, "current", *self.fingerprint("current").values(), current))
                self.assertEqual((earlier, timed, current), (2, 3, 4))
                for text, sequence in {"copied": None, "earlier": None, "timed": timed, "current": current}.items():
                    values = None if sequence is None else (sequence, *self.fingerprint(text).values(), sequence)
                    self.assertEqual(self.recorded(coordinates, text), values)
                later = self.record_turn(coordinates, "later")
                self.assertEqual(self.recorded(coordinates, later), (5, *self.fingerprint("later").values(), 5))
                self.assertIsNone(self.recorded(coordinates, "copied"))

    def test_without_the_number_of_copied_events_a_staged_input_is_recorded_once_it_is_current(self):
        coordinates = self.copied("claude", self.observed("claude", "copied"))
        self.without_count(coordinates)
        staged, event = self.staged_input(2)
        self.append(coordinates, staged)
        self.append(coordinates, event)
        self.assertIsNone(self.recorded(coordinates, event["event_id"]))
        self.make_current(coordinates, event)
        expected = (2, *self.fingerprint("staged text").values(), 3)
        self.assertEqual(self.recorded(coordinates, event["event_id"]), expected)
        self.record_turn(coordinates, "later")
        self.assertEqual(self.recorded(coordinates, event["event_id"]), expected)

    def test_a_database_without_the_table_of_counts_is_read(self):
        for platform in self.PLATFORMS:
            with self.subTest(platform=platform):
                coordinates = self.copied(platform, self.observed(platform, "copied"))
                later = self.record_turn(coordinates, "later")
                database = self.ledger.storage_database_path(coordinates["root"])
                with closing(sqlite3.connect(database)) as connection:
                    connection.execute("DROP TABLE legacy_import_counts")
                self.assertIsNone(self.recorded(coordinates, "copied"))
                self.assertEqual(self.recorded(coordinates, later), (2, *self.fingerprint("later").values(), 2))
                with closing(sqlite3.connect(database)) as connection:
                    self.assertFalse(self.ledger._has_table(connection, "legacy_import_counts"))
                    self.assertIsNone(self.ledger._legacy_prefix_count(connection, platform, self.SESSION))
                    self.assertEqual(self.ledger._legacy_prefix_count(connection, platform, "session-without-files"), 0)


class NamedInputTests(unittest.TestCase):
    """Writes that name the input they answer after a hook recorded a later input, and the revision check."""

    PLATFORMS = ("codex", "claude")
    SESSION = "session-a"

    def setUp(self):
        self.ledger = load_module()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def session(self, platform, name, *, registered_unit=False):
        """Return the coordinates of a new session with an empty transcript.

        With registered_unit, Core code copies the session from the files of an earlier release before any input. Its
        registered execution unit freezes a selectable criterion that has no owner yet, as an ownership binding requires.
        """
        folder = self.base / platform / name
        folder.mkdir(parents=True)
        (folder / "transcript.jsonl").write_text("", encoding="utf-8")
        coordinates = dict(root=folder / "ledger", platform=platform, session_id=self.SESSION)
        if registered_unit:
            row = dict(id="AC1", summary="Verify the first request", source="user-said", selectable=True)
            state = self.ledger.default_state(platform, self.SESSION)
            state.update(acceptance_criteria=[row], work_units=[dict(
                work_unit_id="first", contract_revision=1, kind="execution", selectable=True,
                owner=dict(platform=platform, session_id=self.SESSION),
                criteria=[{key: row[key] for key in ("id", "summary", "source")}])])
            self.ledger.write_json(self.ledger.session_paths(**coordinates)["state"], state)
            self.ledger.migrate_session(**coordinates)
        return coordinates

    def hook_input(self, coordinates, text):
        """Record an input as the platform's hooks record it; return its ID.

        Both hooks record the input. Claude later writes a row and the hook's input ID line.
        """
        if coordinates["platform"] == "codex":
            self.ledger.record_turn(**coordinates, raw_input=text, recording_path="hook")
        else:
            transcript = coordinates["root"].parent / "transcript.jsonl"
            observation = self.ledger.build_input_observation(platform="claude", session_id=self.SESSION, raw_input=text)
            boundary = self.ledger._shared_module("native_transcript").capture_append_boundary(str(transcript))
            self.ledger.stage_native_input(**coordinates, raw_input=text, prompt_id="typed",
                                           observation=observation, transcript_boundary=boundary)
            event = observation["input_event_id"]
            row = dict(type="user", sessionId=self.SESSION, entrypoint="claude-desktop", userType="external",
                       promptSource="sdk", turnOrigin="human", origin=dict(kind="human"), isSidechain=False,
                       promptId="typed", uuid="user-" + event,
                       message=dict(role="user", content=[dict(type="text", text=text)]))
            message = dict(type="attachment", sessionId=self.SESSION, uuid="hook-" + event, parentUuid=row["uuid"],
                           attachment=dict(type="hook_system_message", hookEvent="UserPromptSubmit",
                                           content=self.ledger._shared_module("claude_context_adapter").input_id_line(event)))
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row) + "\n" + json.dumps(message) + "\n")
            self.assertFalse(self.ledger.reconcile_native_inputs(**coordinates)["pending_native_inputs"])
        state = self.ledger.read_session_state(**coordinates)
        self.assertEqual(state["latest_input_digest"], self.ledger.text_digest(text))
        return state["latest_input_event_id"]

    def interpret(self, coordinates, event_id, expected_revision=None):
        """Record the response model's interpretation of the named input."""
        self.ledger.record_turn(**coordinates, expected_input_event_id=event_id, expected_revision=expected_revision,
                                intent_delta={"current_goal": "Answer the named input"})

    def bind(self, coordinates, event_id, expected_revision=None):
        """Bind the registered unit's criterion to its owner with a binding that names the input it answers."""
        state = self.ledger.read_session_state(**coordinates)
        self.ledger.bind_legacy_acceptance_criteria(
            **coordinates, work_unit_id="first", contract_revision=1, expected_input_event_id=event_id,
            expected_revision=state["ledger_revision"] if expected_revision is None else expected_revision,
            expected_criteria=[dict(state["acceptance_criteria"][0])])

    def route(self, coordinates, event_id, expected_revision=None):
        """Record a work selection without work units for the named input."""
        candidate = dict(schema_version="response-route.v2", routing_surface=dict(
            response_mode="normal", boundary_contract="n/a", reason="Answer the named input"),
            declared_remaining_work=dict(schema_version="declared-remaining-work.v1", control="active", items=[]),
            work_units=[], selected_work_unit_ids=[], selected_criteria=[])
        self.ledger.record_response_route(**coordinates, expected_input_event_id=event_id,
                                          expected_revision=expected_revision,
                                          candidate=candidate, boundary_ref=None)

    def read(self, coordinates, *arguments):
        """Run a read of the ledger's command line in this process; return the JSON that it prints."""
        output = io.StringIO()
        with redirect_stdout(output):
            self.ledger.main(["--root", str(coordinates["root"]), "--platform", coordinates["platform"],
                              "--session-id", coordinates["session_id"], *arguments])
        return json.loads(output.getvalue())

    def stored_state(self, coordinates):
        """The state that the database stores, as stored."""
        with closing(sqlite3.connect(self.ledger.storage_database_path(coordinates["root"]))) as connection:
            (raw,) = connection.execute("SELECT state_json FROM sessions WHERE platform=? AND session_id=?",
                                        (coordinates["platform"], coordinates["session_id"])).fetchone()
        return json.loads(raw)

    def change_stored_state(self, coordinates, *, remove=(), **values):
        """Change the state that the database stores, without a ledger write."""
        owner = coordinates["platform"], coordinates["session_id"]
        with self.ledger.storage_transaction(coordinates["root"]) as connection:
            (raw,) = connection.execute("SELECT state_json FROM sessions WHERE platform=? AND session_id=?",
                                        owner).fetchone()
            stored = {key: value for key, value in json.loads(raw).items() if key not in remove}
            connection.execute("UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?",
                               (json.dumps(dict(stored, **values)), *owner))

    def give_input_event_a_delta(self, coordinates, event_id, delta):
        """Add an interpretation to the input's event, as an earlier release recorded an input and a delta in one event.

        Return the event's revision. The stored state stays the same.
        """
        owner = coordinates["platform"], coordinates["session_id"]
        with self.ledger.storage_transaction(coordinates["root"]) as connection:
            ((sequence, raw),) = connection.execute("""SELECT sequence,event_json FROM intent_events
                WHERE platform=? AND session_id=? AND json_extract(event_json,'$.event')='input-observed'
                AND json_extract(event_json,'$.event_id')=?""", (*owner, event_id)).fetchall()
            event = dict(json.loads(raw), intent_delta_status="recorded", intent_delta_digest=self.ledger.json_digest(delta),
                         delta_keys=sorted(delta))
            connection.execute("UPDATE intent_events SET event_json=? WHERE platform=? AND session_id=? AND sequence=?",
                               (json.dumps(event, ensure_ascii=False, sort_keys=True), *owner, sequence))
        return event["ledger_revision"]

    def revision_before_a_later_input(self, platform, name, *, registered_unit=False):
        """Record an input, the response model's interpretation of it, and then a later input by the hooks.

        Return the coordinates, the first input's ID and the revision that the response model read after its record.
        """
        coordinates = self.session(platform, name, registered_unit=registered_unit)
        first = self.hook_input(coordinates, "first request")
        self.interpret(coordinates, first)
        revision = self.ledger.read_session_state(**coordinates)["ledger_revision"]
        self.hook_input(coordinates, "second request")
        self.assertLess(revision, self.ledger.read_session_state(**coordinates)["ledger_revision"])
        return coordinates, first, revision

    def test_incomplete_imported_transport_records_cannot_bind_or_block_a_new_input(self):
        coordinates = self.session("claude", "incomplete")
        owner = dict(platform="claude", session_id=self.SESSION)
        paths = self.ledger.session_paths(**coordinates)
        self.ledger.write_json(paths["state"], self.ledger.default_state(**owner))
        events = [dict(owner, event="native-input-staged"),
                  dict(owner, event="native-input-resolved", native_row={"start_offset": 99}),
                  dict(owner, event="native-input-resolved", link_key="orphan", transport_observation_id=[])]
        paths["events"].write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        self.ledger.migrate_session(**coordinates)
        self.ledger.record_turn(**coordinates, raw_input="new")
        fresh = self.ledger.read_session_state(**coordinates)["latest_input_event_id"]
        self.assertEqual(self.read(coordinates, "--read-intent")["unnamed_input_event_ids"], [fresh])
        self.interpret(coordinates, fresh)
        with self.ledger._read_connection(coordinates["root"]) as connection:
            locator = self.ledger._input_row_locator(connection, "claude", self.SESSION, fresh)
        self.assertIsNone(locator["link_key"])
        self.assertIsNone(locator["native_row"])
        self.assertEqual(self.ledger.read_session_events(**coordinates)[:len(events)], events)

    def test_explicit_empty_id_is_not_an_unconditional_read(self):
        coordinates = self.session("codex", "empty")
        self.hook_input(coordinates, "new")
        with self.assertRaisesRegex(SystemExit, "not recorded in this session"):
            self.read(coordinates, "--read-state", "--expected-input-event-id", "")

    def test_writes_that_name_an_earlier_input_after_a_later_input_succeed_and_record_it_as_answered(self):
        writers = dict(interpretation=self.interpret, ownership=self.bind, route=self.route)
        for platform in self.PLATFORMS:
            for name, write in writers.items():
                with self.subTest(platform=platform, writer=name):
                    coordinates = self.session(platform, name, registered_unit=name == "ownership")
                    first = self.hook_input(coordinates, "first request")
                    second = self.hook_input(coordinates, "second request")
                    before = self.ledger.read_session_state(**coordinates)
                    with self.assertRaisesRegex(ValueError, "unrecorded input"):
                        write(coordinates, "unrecorded-input")
                    self.assertEqual(self.ledger.read_session_state(**coordinates), before)
                    write(coordinates, first)
                    state = self.ledger.read_session_state(**coordinates)
                    self.assertEqual((state["latest_input_event_id"], state["answered_input_event_id"]), (second, first))
                    self.assertEqual(self.ledger.read_session_events(**coordinates)[-1]["input_event_id"], first)
                    reference = self.read(coordinates, "--read-intent")
                    self.assertEqual((reference["input_event_id"], reference["answered_input_event_id"]), (second, first))
                    self.read(coordinates, "--read-state", "--expected-input-event-id", first)
                    with self.assertRaisesRegex(SystemExit, "not recorded in this session"):
                        self.read(coordinates, "--read-state", "--expected-input-event-id", "unrecorded-input")

    def test_hook_inputs_after_a_read_revision_keep_it_current_for_writes_that_name_the_earlier_input(self):
        writers = dict(interpretation=(self.interpret, "intent-updated"),
                       route=(self.route, "response-route-recorded"),
                       ownership=(self.bind, "acceptance-criteria-ownership-bound"))
        for platform in self.PLATFORMS:
            for name, (write, event) in writers.items():
                with self.subTest(platform=platform, writer=name):
                    coordinates, first, revision = self.revision_before_a_later_input(
                        platform, name, registered_unit=name == "ownership")
                    self.read(coordinates, "--read-state", "--expected-revision", str(revision))
                    write(coordinates, first, expected_revision=revision)
                    self.assertEqual(self.ledger.read_session_events(**coordinates)[-1]["event"], event)

    def test_a_model_record_after_the_read_revision_makes_that_revision_stale(self):
        for platform in self.PLATFORMS:
            for name, record in dict(route=self.route, interpretation=self.interpret).items():
                with self.subTest(platform=platform, later=name):
                    coordinates, first, revision = self.revision_before_a_later_input(platform, name)
                    record(coordinates, first)
                    before = self.ledger.read_session_state(**coordinates), self.ledger.read_session_events(**coordinates)
                    with self.assertRaisesRegex(ValueError, "revision"):
                        self.interpret(coordinates, first, expected_revision=revision)
                    with self.assertRaisesRegex(ValueError, "revision"):
                        self.route(coordinates, first, expected_revision=revision)
                    with self.assertRaisesRegex(SystemExit, "State revision changed"):
                        self.read(coordinates, "--read-state", "--expected-revision", str(revision))
                    self.assertEqual((self.ledger.read_session_state(**coordinates),
                                      self.ledger.read_session_events(**coordinates)), before)

    def test_a_revision_above_the_ledger_revision_or_not_an_integer_is_rejected(self):
        for platform in self.PLATFORMS:
            with self.subTest(platform=platform):
                coordinates, first, revision = self.revision_before_a_later_input(platform, "invalid-revision")
                before = self.ledger.read_session_state(**coordinates)
                above = before["ledger_revision"] + 1
                for value in (above, float(revision), str(revision), True):
                    with self.subTest(revision=value), self.assertRaisesRegex(ValueError, "revision"):
                        self.interpret(coordinates, first, expected_revision=value)
                with self.assertRaisesRegex(SystemExit, "State revision changed"):
                    self.read(coordinates, "--read-state", "--expected-revision", str(above))
                self.assertEqual(self.ledger.read_session_state(**coordinates), before)

    def earlier_release_state(self, platform, history):
        """Record a first input, its interpretation and a later input; then remove the two fields that this release adds.

        In the separate history, the response model's interpretation follows the first input in its own event. In the
        combined history, an earlier release recorded the first input and its interpretation in one input event.
        Return the coordinates, the first input's ID and the revision of the response model's last record.
        """
        if history == "separate":
            coordinates, first, revision = self.revision_before_a_later_input(platform, history)
        else:
            coordinates = self.session(platform, history)
            first = self.hook_input(coordinates, "first request")
            revision = self.give_input_event_a_delta(coordinates, first, {"current_goal": "Answer the first request"})
            self.hook_input(coordinates, "second request")
        self.change_stored_state(coordinates, remove=("answered_input_event_id", "non_input_revision"))
        return coordinates, first, revision

    def test_the_first_write_to_an_earlier_release_state_stores_the_revision_of_its_last_model_record_for_the_check(self):
        histories = [(platform, "separate") for platform in self.PLATFORMS] + [("codex", "combined")]
        for platform, history in histories:
            with self.subTest(platform=platform, history=history):
                coordinates, first, revision = self.earlier_release_state(platform, history)
                # Without a stored value, the check takes the revision of the response model's last record from the events.
                self.read(coordinates, "--read-state", "--expected-revision", str(revision))
                with self.assertRaisesRegex(SystemExit, "State revision changed"):
                    self.read(coordinates, "--read-state", "--expected-revision", str(revision - 1))
                # The first write, a hook's input record, stores that revision.
                self.hook_input(coordinates, "third request")
                self.assertEqual(self.stored_state(coordinates)["non_input_revision"], revision)
                # A later check uses the stored value, not the events.
                self.change_stored_state(coordinates, non_input_revision=revision + 1)
                with self.assertRaisesRegex(SystemExit, "State revision changed"):
                    self.read(coordinates, "--read-state", "--expected-revision", str(revision))
                self.interpret(coordinates, first, expected_revision=revision + 1)
                state = self.stored_state(coordinates)
                self.assertEqual(state["answered_input_event_id"], first)
                self.assertEqual(state["non_input_revision"], state["ledger_revision"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

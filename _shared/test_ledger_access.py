"""Loading the session-intent ledger once and checking the coordinates a caller supplies. Python standard library."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger_access
import source_reference


class DegradeMarkerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.owner = ('codex', 's')
        self.location = (self.root, *self.owner)
        self.path = self.root / 'codex' / 's' / 'ledger-degraded.json'

    def marker(self):
        return json.loads(self.path.read_text(encoding='utf-8'))

    def test_one_key_per_delivery_without_loading_the_ledger_or_saving_the_prompt(self):
        with mock.patch.object(ledger_access, 'load_ledger', side_effect=AssertionError):
            a = ledger_access.unrecorded_input('private text', input_event_id='event', turn_id='turn')
            b = ledger_access.unrecorded_input('private text', turn_id=1)
            self.assertEqual(a, dict(transport_observation_id=ledger_access.unrecorded_input_key(a),
                                    input_event_id='event', input_digest=source_reference.text_digest('private text'),
                                    turn_id='turn'))
            self.assertIsNone(b['turn_id'])
            self.assertIsNone(b['input_event_id'])
            self.assertNotEqual(ledger_access.unrecorded_input_key(a), ledger_access.unrecorded_input_key(b))
            ledger_access.write_degrade_marker(*self.location, entry=a)
            first = self.marker()
            self.assertEqual(first['reason'], 'input-recording-unfinished')
            self.assertEqual(first['schema_version'], 'session-intent-degrade.v1')
            self.assertRegex(first['ts'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
            ledger_access.write_degrade_marker(*self.location, reason='ledger-write-failed', entry=a)
            ledger_access.write_degrade_marker(*self.location, entry=b)
            self.assertEqual(self.marker()['reason'], 'ledger-write-failed')
            self.assertEqual(ledger_access.unrecorded_inputs(*self.location), [a, b])
            self.assertNotIn(b'private text', self.path.read_bytes())

    def test_concurrent_writers_keep_every_key_and_clear_only_the_snapshot(self):
        entries = [ledger_access.unrecorded_input('same') for _ in range(8)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda e: ledger_access.write_degrade_marker(*self.location, entry=e), entries))
        snapshot = ledger_access.unrecorded_inputs(*self.location)
        self.assertCountEqual(snapshot, entries)
        later = ledger_access.unrecorded_input('later')
        ledger_access.write_degrade_marker(*self.location, entry=later)
        ledger_access.clear_unrecorded_inputs(*self.location, {ledger_access.unrecorded_input_key(e) for e in snapshot})
        self.assertEqual(ledger_access.unrecorded_inputs(*self.location), [later])
        ledger_access.clear_unrecorded_inputs(*self.location, {ledger_access.unrecorded_input_key(later)})
        ledger_access.clear_unrecorded_inputs(*self.location, set())
        self.assertFalse(self.path.exists())

    def test_merge_keeps_destination_metadata_and_adds_only_new_source_keys(self):
        source = self.root / 'source'
        a, b = [ledger_access.unrecorded_input('same') for _ in range(2)]
        ledger_access.merge_degrade_marker(source, *self.location)
        self.assertFalse(self.path.parent.exists())
        self.path.parent.mkdir(parents=True)
        legacy = dict(schema_version='session-intent-degrade.v1', reason='ledger-broken', ts='original')
        self.path.write_text(json.dumps(legacy), encoding='utf-8')
        ledger_access.write_degrade_marker(*self.location, entry=a)
        for entry in (b, a):
            ledger_access.write_degrade_marker(source, *self.owner, entry=entry)
        ledger_access.merge_degrade_marker(source, *self.location)
        self.assertEqual(self.marker(), dict(legacy, unrecorded_inputs=[a, b]))
        self.path.unlink()
        ledger_access.merge_degrade_marker(source, *self.location)
        self.assertEqual(self.marker()['unrecorded_inputs'], [b, a])
        self.assertEqual(self.marker()['reason'], 'input-recording-unfinished')

    def test_reads_filter_incomplete_items_but_a_broken_source_cannot_replace_the_destination(self):
        self.assertEqual(ledger_access.unrecorded_inputs(*self.location), [])
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b'{')
        self.assertEqual(ledger_access.unrecorded_inputs(*self.location), [])
        dest = self.root / 'destination'
        with self.assertRaises(ValueError):
            ledger_access.merge_degrade_marker(self.root, dest, *self.owner)
        self.assertFalse(dest.exists())
        entry = ledger_access.unrecorded_input('prompt')
        ledger_access.write_degrade_marker(*self.location, entry=entry)
        self.assertEqual(self.marker()['reason'], 'input-recording-unfinished')
        marker = self.marker()
        marker['unrecorded_inputs'].extend([None, {'turn_id': 'x'}])
        self.path.write_text(json.dumps(marker), encoding='utf-8')
        self.assertEqual(ledger_access.unrecorded_inputs(*self.location), [entry])

    def test_corrupt_field_types_are_skipped_for_intake_and_rejected_when_copying(self):
        entry = ledger_access.unrecorded_input('good')
        ledger_access.write_degrade_marker(*self.location, entry=entry)
        for key in ledger_access.UNRECORDED_INPUT_KEYS:
            with self.subTest(key=key):
                data = self.marker()
                data['unrecorded_inputs'] = [dict(entry, **{key: []}), entry]
                self.path.write_text(json.dumps(data), encoding='utf-8')
                self.assertEqual(ledger_access.unrecorded_inputs(*self.location), [entry])
                with self.assertRaises(ValueError):
                    ledger_access.merge_degrade_marker(self.root, self.root / 'dest', *self.owner)
                with self.assertRaises(ValueError):
                    ledger_access.unrecorded_inputs(*self.location, strict=True)

    def test_bad_marker_metadata_does_not_prevent_cleanup_or_override_the_source_reason(self):
        source = self.root / 'source'
        old = ledger_access.unrecorded_input('old')
        ledger_access.write_degrade_marker(*self.location, entry=old)
        ledger_access.write_degrade_marker(source, *self.owner, reason='ledger-broken')
        original = self.marker()
        for field, value in (('reason', None), ('ts', 42)):
            with self.subTest(field=field):
                damaged = json.dumps(dict(original, **{field: value}))
                self.path.write_text(damaged, encoding='utf-8')
                ledger_access.merge_degrade_marker(source, *self.location)
                self.assertEqual(self.marker()['reason'], 'ledger-broken')
                self.assertEqual(self.marker()['unrecorded_inputs'], [old])
                self.path.write_text(damaged, encoding='utf-8')
                ledger_access.write_degrade_marker(*self.location)
                self.assertEqual(self.marker()['reason'], 'input-recording-unfinished')
                self.assertEqual(self.marker()['unrecorded_inputs'], [old])
                ledger_access.clear_unrecorded_inputs(*self.location, {ledger_access.unrecorded_input_key(old)})
                self.assertFalse(self.path.exists())

    def test_retirement_and_lock_failure_prevent_marker_mutation(self):
        with mock.patch('runtime_config.load_config', return_value={'retired_ledger_roots': [str(self.root)]}):
            with self.assertRaises(ledger_access.RetiredLedgerRoot):
                ledger_access.write_degrade_marker(*self.location)
        self.assertFalse(self.path.parent.exists())
        with mock.patch('file_lock.exclusive', side_effect=OSError) as exclusive, self.assertRaises(OSError):
            ledger_access.write_degrade_marker(*self.location)
        exclusive.assert_called_once_with(self.path.with_name('ledger-degraded.json.lock'), must_lock=True)
        self.assertFalse(self.path.exists())


class LoadLedgerTests(unittest.TestCase):
    def test_the_sibling_ledger_loads_once_and_is_the_module_python_knows_by_its_name(self):
        first = ledger_access.load_ledger()
        second = ledger_access.load_ledger()
        self.assertIs(first, second)
        self.assertEqual(Path(first.__file__).resolve(), ledger_access.LEDGER_PATH)
        self.assertIs(sys.modules[first.__name__], first)
        self.assertTrue(callable(first.validate_identity))

    def test_an_absent_ledger_is_reported_as_unavailable(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ledger_access.LedgerUnavailable) as caught:
                ledger_access.load_ledger(Path(folder) / 'session_intent_ledger.py')
        self.assertIsInstance(caught.exception, ImportError)

    def test_a_broken_ledger_raises_its_own_import_error_and_leaves_no_module_behind(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'session_intent_ledger.py'
            path.write_text('import ghost_alice_missing_dependency_for_test\n', encoding='utf-8')
            before = set(sys.modules)
            with self.assertRaises(ImportError) as caught:
                ledger_access.load_ledger(path)
        self.assertNotIsInstance(caught.exception, ledger_access.LedgerUnavailable)
        self.assertEqual(caught.exception.name, 'ghost_alice_missing_dependency_for_test')
        self.assertEqual(set(sys.modules) - before, set())


class CoordinatesTests(unittest.TestCase):
    def test_valid_coordinates_return_the_ledger_the_resolved_root_and_the_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            for platform in ('claude', 'codex', 'future-host'):
                with self.subTest(platform=platform):
                    core, root, owner = ledger_access.coordinates(ledger_access.source_environment(
                        platform, 'session-1', root=folder))
                    self.assertIs(core, ledger_access.load_ledger())
                    self.assertEqual(root, Path(folder).resolve())
                    self.assertEqual(owner, dict(platform=platform, session_id='session-1'))

    def test_each_rejection_carries_its_reason(self):
        root = tempfile.gettempdir()
        cases = {
            'ledger-root-unavailable': dict(GHOST_ALICE_PLATFORM='claude', GHOST_ALICE_SESSION_ID='s'),
            'owner-mismatch': dict(GHOST_ALICE_SESSION_INTENT_ROOT=root, GHOST_ALICE_PLATFORM='', GHOST_ALICE_SESSION_ID='s'),
        }
        cases['owner-mismatch (empty session)'] = dict(GHOST_ALICE_SESSION_INTENT_ROOT=root, GHOST_ALICE_PLATFORM='codex', GHOST_ALICE_SESSION_ID='')
        cases['owner-mismatch (host conflict)'] = dict(GHOST_ALICE_SESSION_INTENT_ROOT=root, GHOST_ALICE_PLATFORM='codex',
                                                       GHOST_ALICE_SESSION_ID='s', CODEX_THREAD_ID='other')
        for name, source in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(ledger_access.CoordinateError) as caught:
                    ledger_access.coordinates(source)
                self.assertEqual(caught.exception.reason, name.split(' ')[0])

    def test_an_empty_or_equal_codex_thread_is_not_a_conflict(self):
        for thread in ('', 's'):
            with self.subTest(thread=repr(thread)):
                source = dict(GHOST_ALICE_SESSION_INTENT_ROOT=tempfile.gettempdir(), GHOST_ALICE_PLATFORM='codex',
                              GHOST_ALICE_SESSION_ID='s', CODEX_THREAD_ID=thread)
                self.assertEqual(ledger_access.coordinates(source)[2], dict(platform='codex', session_id='s'))

    def test_an_inexact_identity_is_rejected_by_the_ledger_rule(self):
        source = dict(GHOST_ALICE_SESSION_INTENT_ROOT=tempfile.gettempdir(), GHOST_ALICE_PLATFORM='claude',
                      GHOST_ALICE_SESSION_ID='a b')
        with self.assertRaisesRegex(ValueError, 'invalid ledger identity') as caught:
            ledger_access.coordinates(source)
        self.assertNotIsInstance(caught.exception, ledger_access.CoordinateError)


class SourceEnvironmentTests(unittest.TestCase):
    def test_three_keys_alone_by_default(self):
        self.assertEqual(ledger_access.source_environment('codex', 's', root='/r'),
                         dict(GHOST_ALICE_SESSION_INTENT_ROOT='/r', GHOST_ALICE_PLATFORM='codex', GHOST_ALICE_SESSION_ID='s'))

    def test_the_native_dir_key_follows_the_platform_and_the_environment_is_copied(self):
        base = dict(HOME='/home/x', GHOST_ALICE_SESSION_ID='old')
        folder = Path(tempfile.gettempdir())
        source = ledger_access.source_environment('claude', 's', root=folder / 'r', native_dir=folder / 'n', environment=base)
        self.assertEqual(source, dict(HOME='/home/x', GHOST_ALICE_SESSION_INTENT_ROOT=str(folder / 'r'),
                                      GHOST_ALICE_PLATFORM='claude', GHOST_ALICE_SESSION_ID='s',
                                      GHOST_ALICE_CLAUDE_DIR=str(folder / 'n')))
        self.assertEqual(base['GHOST_ALICE_SESSION_ID'], 'old')
        self.assertIn('GHOST_ALICE_CODEX_DIR', ledger_access.source_environment('codex', 's', root='/r', native_dir='/n'))
        with self.assertRaisesRegex(ValueError, 'native directory adapter'):
            ledger_access.source_environment('future-host', 's', root='/r', native_dir='/n')

    def test_without_a_root_the_environment_keeps_its_own(self):
        source = ledger_access.source_environment('claude', 's', environment=dict(GHOST_ALICE_SESSION_INTENT_ROOT='/kept'))
        self.assertEqual(source['GHOST_ALICE_SESSION_INTENT_ROOT'], '/kept')
        self.assertNotIn('GHOST_ALICE_SESSION_INTENT_ROOT', ledger_access.source_environment('claude', 's'))


if __name__ == '__main__':
    unittest.main()

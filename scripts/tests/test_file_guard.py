"""Regression contract for exact protected-file state across tool boundaries."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '_shared'))
from symlink_testing import fixture_symlink  # noqa: E402

GUARD = ROOT / 'boundary-contract/scripts/file_guard.py'
# NTFS represents 100 ns ticks. This value fits a tick but cannot round-trip through a JavaScript Number.
EXACT_TIME = 1790549365245769900
TICK_NS = 100 if os.name == 'nt' else 1
NODE = shutil.which('node')


def invoke(*args):
    return subprocess.run([sys.executable, '-B', str(GUARD), *args], text=True, capture_output=True)


def capture(path):
    result = invoke('capture', '--path', str(path))
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert isinstance(data['token'], str)
    return data['token']


class FileGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp_path = Path(temporary.name).resolve()
        self.protected = self.tmp_path / 'protected.txt'
        self.protected.write_bytes(b'user-owned content\n')
        os.utime(self.protected, ns=(EXACT_TIME, EXACT_TIME))
        self.assertEqual(self.protected.stat().st_mtime_ns, EXACT_TIME)

    def test_windows_path_and_handle_clocks_must_each_remain_stable(self):
        spec = importlib.util.spec_from_file_location('fixture_guard', GUARD)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        original = self.protected.lstat()

        def observed(ctime, **changes):
            fields = {key: getattr(original, key) for key in
                      ('st_dev', 'st_ino', 'st_mode', 'st_size', 'st_mtime_ns')}
            return SimpleNamespace(**{**fields, 'st_ctime_ns': ctime, **changes})

        def record(last_path, first_handle, last_handle):
            with mock.patch.object(guard, 'sys', SimpleNamespace(platform='win32')), \
                    mock.patch.object(guard, '_path', return_value=self.protected), \
                    mock.patch.object(Path, 'lstat', side_effect=[observed(1), last_path]), \
                    mock.patch.object(guard.os, 'fstat', side_effect=[first_handle, last_handle]):
                return guard._record(str(self.protected))

        self.assertEqual(record(observed(1), observed(2), observed(2))['mtime_ns'], str(EXACT_TIME))
        other = observed(2, st_ino=original.st_ino + 1)
        for inputs in ((observed(3), observed(2), observed(2)),
                       (observed(1), observed(2), observed(3)),
                       (observed(1), other, other)):
            with self.subTest(inputs=inputs), self.assertRaises(guard.GuardError):
                record(*inputs)

    def test_exact_time_survives_real_javascript_roundtrip(self):
        protected = self.protected
        token = capture(protected)
        self.assertIsNotNone(NODE)
        proc = subprocess.run([NODE, '-e', 'process.stdout.write(JSON.stringify(JSON.parse(process.argv[1])))', json.dumps({'token': token})], text=True, capture_output=True, check=True)
        transported = json.loads(proc.stdout)['token']
        result = invoke('check', '--token', transported)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)['unchanged'] is True
        assert protected.read_bytes() == b'user-owned content\n'
        assert protected.stat().st_mtime_ns == EXACT_TIME


    def test_one_native_tick_of_real_drift_is_not_rounded_away(self):
        protected = self.protected
        token = capture(protected)
        os.utime(protected, ns=(EXACT_TIME, EXACT_TIME + TICK_NS))
        self.assertEqual(protected.stat().st_mtime_ns, EXACT_TIME + TICK_NS)
        result = invoke('check', '--token', token)
        assert result.returncode != 0
        assert 'mtime_ns' in result.stderr

    def test_a_one_nanosecond_difference_in_the_token_is_rejected(self):
        prefix, payload = capture(self.protected).split(':', 1)
        record = json.loads(base64.urlsafe_b64decode(payload))
        self.assertEqual(record['files'][0]['mtime_ns'], str(EXACT_TIME))
        record['files'][0]['mtime_ns'] = str(EXACT_TIME + 1)
        changed = prefix + ':' + base64.urlsafe_b64encode(json.dumps(record).encode()).decode()
        result = invoke('check', '--token', changed)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('mtime_ns', result.stderr)


    def test_changed_content_with_original_timestamp_is_rejected(self):
        protected = self.protected
        token = capture(protected)
        protected.write_bytes(b'evil-owned content\n')
        os.utime(protected, ns=(EXACT_TIME, EXACT_TIME))
        result = invoke('check', '--token', token)
        assert result.returncode != 0
        assert 'sha256' in result.stderr


    def test_replaced_file_with_same_content_and_time_is_rejected(self):
        protected = self.protected
        token = capture(protected)
        replacement = protected.with_name('replacement.txt')
        replacement.write_bytes(protected.read_bytes())
        os.utime(replacement, ns=(EXACT_TIME, EXACT_TIME))
        replacement.replace(protected)
        result = invoke('check', '--token', token)
        assert result.returncode != 0
        assert 'inode' in result.stderr


    def test_symlink_capture_is_rejected(self):
        protected = self.protected
        link = protected.with_name('alias.txt')
        fixture_symlink(link, protected)
        result = invoke('capture', '--path', str(link))
        assert result.returncode != 0
        assert 'symlink' in result.stderr.lower()


    def test_symlink_substitution_is_rejected(self):
        protected = self.protected
        token = capture(protected)
        target = protected.with_name('target.txt')
        protected.rename(target)
        fixture_symlink(protected, target)
        result = invoke('check', '--token', token)
        assert result.returncode != 0
        assert 'symlink' in result.stderr.lower()


    def test_parent_traversal_cannot_hide_symlink_target(self):
        tmp_path = self.tmp_path
        first = tmp_path / 'a'
        second = tmp_path / 'b'
        first.mkdir()
        (second / 'child').mkdir(parents=True)
        (first / 'protected.txt').write_text('wrong file')
        (second / 'protected.txt').write_text('actual protected file')
        fixture_symlink(first / 'alias', second / 'child', target_is_directory=True)
        requested = first / 'alias' / '..' / 'protected.txt'
        # Win32 collapses '..' before it follows a symlink. In both cases the guard must reject traversal.
        self.assertEqual(requested.read_text(), 'wrong file' if os.name == 'nt' else 'actual protected file')
        result = invoke('capture', '--path', str(requested))
        assert result.returncode != 0
        assert 'parent traversal' in result.stderr.lower()


    def test_all_protected_files_are_checked_without_writes(self):
        protected = self.protected
        other = protected.with_name('other.txt')
        other.write_bytes(b'other')
        before = set(protected.parent.iterdir())
        result = invoke('capture', '--path', str(protected), '--path', str(other))
        assert result.returncode == 0, result.stderr
        token = json.loads(result.stdout)['token']
        assert invoke('check', '--token', token).returncode == 0
        other.write_bytes(b'change')
        assert invoke('check', '--token', token).returncode != 0
        assert set(protected.parent.iterdir()) == before


    def test_malformed_tokens_fail_closed(self):
        for token in ['', 'not-a-token', 'file-guard-v1:e30=']:
            with self.subTest(token=token):
                result = invoke('check', '--token', token)
                assert result.returncode != 0
                assert 'invalid' in result.stderr.lower()


    def test_numeric_timestamp_token_is_rejected(self):
        protected = self.protected
        token = capture(protected)
        prefix, payload = token.split(':', 1)
        record = json.loads(base64.urlsafe_b64decode(payload))
        record['files'][0]['mtime_ns'] = EXACT_TIME
        malformed = prefix + ':' + base64.urlsafe_b64encode(json.dumps(record).encode()).decode()
        result = invoke('check', '--token', malformed)
        assert result.returncode != 0
        assert 'invalid' in result.stderr.lower()

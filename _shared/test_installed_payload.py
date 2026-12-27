"""installed_payload: the install record's schema, read, the one writer under the install lock, and the one-time migration."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install_lock  # noqa: E402
import installed_payload  # noqa: E402
from symlink_testing import fixture_symlink  # noqa: E402


def _hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _entry(**overrides) -> dict:
    entry = {"name": "alpha", "kind": "skill", "mode": "link", "provider": "core", "source": "/src/alpha",
             "source_commit": "c0ffee", "used_by": ["claude"], "link_target": "/src/alpha",
             "installed_at": "2026-10-20T00:00:00+00:00", "baseline": "recorded"}
    entry.update(overrides)
    return entry


class RecordCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.ghost = self.home / ".ghost-alice"
        self.ghost.mkdir()
        self.record = installed_payload.path(self.ghost)

    def tearDown(self):
        self.temp.cleanup()

    def hold_lock(self) -> None:
        generation = install_lock.acquire_lock(self.ghost / "install.lock", owner="installer:install:claude:test")
        self.addCleanup(install_lock.release_lock, self.ghost / "install.lock", generation)


class PendingSourceTests(RecordCase):
    """The source facts that an earlier installer's interrupted activation left in their own file."""

    def setUp(self):
        super().setUp()
        self.file = self.ghost / installed_payload.PENDING_SOURCE_FILENAME
        self.package, self.checkout = str(self.home / 'package'), str(self.home / 'checkout')
        self.ledger = str(self.home / 'checkout/records')
        self.pending = {'active_root': self.package, 'source': self.source_for('claude')}

    def source_for(self, *hosts):
        return {'root': self.checkout,
                'ledger_source_roots': {self.ledger: {'source_root': self.checkout, 'hosts': list(hosts)}}}

    def left(self, pending=None) -> bytes:
        self.file.write_text(json.dumps(self.pending if pending is None else pending), encoding='utf-8')
        return self.file.read_bytes()

    def test_the_reader_returns_the_saved_facts_and_none_without_the_file(self):
        self.assertIsNone(installed_payload.pending_source(self.ghost))
        content = self.left()
        self.assertEqual(installed_payload.pending_source(self.ghost), self.pending)
        self.assertEqual(self.file.read_bytes(), content)

    def test_the_reader_refuses_content_that_names_no_package_source_or_relationship(self):
        source, relations = self.pending['source'], self.pending['source']['ledger_source_roots']
        contents = {
            'not JSON': b'{',
            'a list': json.dumps([self.pending]).encode(),
            'no package': json.dumps({'source': source}).encode(),
            'a relative package': json.dumps(dict(self.pending, active_root='package')).encode(),
            'no source': json.dumps({'active_root': self.package}).encode(),
            'a source that is a path': json.dumps(dict(self.pending, source=self.checkout)).encode(),
            'no source root': json.dumps(dict(self.pending, source={'ledger_source_roots': relations})).encode(),
            'a relative source root': json.dumps(dict(self.pending, source=dict(source, root='checkout'))).encode(),
            'no relationships': json.dumps(dict(self.pending, source={'root': self.checkout})).encode(),
            'a list of relationships': json.dumps(dict(
                self.pending, source=dict(source, ledger_source_roots=[self.ledger]))).encode(),
            'a relationship without hosts': json.dumps(dict(self.pending, source=dict(
                source, ledger_source_roots={self.ledger: {'source_root': self.checkout}}))).encode(),
        }
        for label, content in contents.items():
            with self.subTest(content=label):
                self.file.write_bytes(content)
                with self.assertRaises(installed_payload.RecordError):
                    installed_payload.pending_source(self.ghost)
                self.assertEqual(self.file.read_bytes(), content)

    def test_the_reader_refuses_a_folder_and_a_link(self):
        self.file.mkdir()
        with self.assertRaises(installed_payload.RecordError):
            installed_payload.pending_source(self.ghost)
        self.file.rmdir()
        outside = self.home / 'outside.json'
        outside.write_text(json.dumps(self.pending), encoding='utf-8')
        fixture_symlink(self.file, outside)
        with self.assertRaises(installed_payload.RecordError):
            installed_payload.pending_source(self.ghost)
        self.assertTrue(self.file.is_symlink())

    def test_only_the_record_of_the_interrupted_activation_matches(self):
        installer, paths = {'active_root': self.package}, {self.ledger: self.checkout}
        record = {'installer': installer, 'source': {'root': self.checkout, 'ledger_source_roots': paths}}
        self.assertTrue(installed_payload.matches_pending(record, self.pending))
        self.assertTrue(installed_payload.matches_pending(
            {'installer': installer, 'source': {'root': self.checkout}},
            {'active_root': self.package, 'source': {'root': self.checkout, 'ledger_source_roots': {}}}))
        others = {
            'no record': {},
            'no package': dict(record, installer={}),
            'another package': dict(record, installer={'active_root': self.package + '-next'}),
            'no source': {'installer': installer},
            'another source': dict(record, source={'root': self.checkout + '-next', 'ledger_source_roots': paths}),
            'no relationship': dict(record, source={'root': self.checkout}),
            'another path': dict(record, source={
                'root': self.checkout, 'ledger_source_roots': {self.ledger + '-next': self.checkout}}),
            'another source of the path': dict(record, source={
                'root': self.checkout, 'ledger_source_roots': {self.ledger: self.checkout + '-next'}}),
            'the hosts of a later publication': dict(record, source=self.source_for('codex')),
        }
        for label, other in others.items():
            with self.subTest(record=label):
                self.assertFalse(installed_payload.matches_pending(other, self.pending))

    def test_a_record_write_neither_reads_nor_changes_the_file(self):
        self.hold_lock()
        paths = {'root': self.checkout, 'ledger_source_roots': {self.ledger: self.checkout}}
        for label, content in {'matching': json.dumps(self.pending).encode(),
                               'of another package': json.dumps(dict(self.pending, active_root='/other')).encode(),
                               'unreadable': b'{'}.items():
            with self.subTest(pending=label):
                installed_payload.update(self.ghost, {'installer': {'active_root': self.package}, 'source': paths})
                self.file.write_bytes(content)
                installed_payload.update(self.ghost, {'targets': {'/alpha': _entry()}})
                record = installed_payload.read(self.ghost)
                self.assertEqual((record['schema_version'], record['source'], list(record['targets'])),
                                 (2, paths, ['/alpha']))
                self.assertEqual(self.file.read_bytes(), content)
                installed_payload.update(self.ghost, {'source': self.source_for('codex')})
                record = installed_payload.read(self.ghost)
                self.assertEqual((record['schema_version'], record['source']), (3, self.source_for('codex')))
                self.assertEqual(self.file.read_bytes(), content)
                self.file.unlink()


class SchemaAndWriteTests(RecordCase):
    def test_host_attribution_uses_a_versioned_detail_until_the_relation_is_released(self):
        self.hold_lock()
        ledger = str(self.home / 'original/ledger')
        original = str(self.home / 'original')
        relation = {'source_root': original, 'hosts': ['claude']}
        from installer.transaction import LedgerLocations
        observed = LedgerLocations({}, source_roots={ledger: relation})
        def publish(root):
            section = observed.publication_source({'root': root})
            return installed_payload.update(self.ghost, {'source': section})

        compatible = installed_payload.update(self.ghost, {'source': {'root': original, 'ledger_source_roots': {}}})
        self.assertEqual(publish(original)['source']['ledger_source_roots'][ledger], relation)
        attributed = publish(str(self.home / 'replacement'))
        self.assertEqual(attributed['schema_version'], 3)
        self.assertEqual(attributed['source']['ledger_source_roots'][ledger], relation)
        detail = self.ghost / 'installed-payload-v3.json'
        self.assertEqual(json.loads(detail.read_bytes()), attributed)
        for name in ('installed-payload-v2.json', 'installed-payload.json'):
            self.assertEqual(json.loads((self.ghost / name).read_bytes()),
                             {'schema_version': 3, 'record_file': detail.name})
        before = {name: (self.ghost / name).read_bytes() for name in installed_payload.RECORD_FILENAMES}
        real_unlink = Path.unlink
        def interrupt_demote(path, *args, **kwargs):
            if path == detail:
                raise OSError('attributed detail still present')
            return real_unlink(path, *args, **kwargs)
        observed.source_roots.clear()
        with mock.patch.object(Path, 'unlink', interrupt_demote), self.assertRaisesRegex(OSError, 'detail still present'):
            publish(original)
        self.assertEqual({name: (self.ghost / name).read_bytes() for name in before}, before)
        self.assertEqual(installed_payload.read(self.ghost), attributed)
        self.assertEqual(publish(original), compatible)
        self.assertFalse(detail.exists())
        self.assertEqual(installed_payload.read(self.ghost), compatible)

    def test_legacy_record_is_migrated_without_leaving_new_targets_writable_by_old_installer(self):
        self.hold_lock()
        old = {"schema_version": 1, "targets": {"/old": _entry()},
               "source": {"root": "/development", "commit": "old"}}
        legacy = self.ghost / installed_payload.LEGACY_FILENAME
        legacy.write_text(json.dumps(old), encoding="utf-8")
        installed_payload.update(self.ghost, {"targets": {"/new": _entry(name="new")}})
        self.assertTrue((self.ghost / "installed-payload-v2.json").is_file())
        detail = json.loads((self.ghost / "installed-payload-v2.json").read_text())
        self.assertEqual(detail["schema_version"], 2)
        self.assertEqual(set(detail["targets"]), {"/old", "/new"})
        self.assertEqual(detail["source"], old["source"])
        marker = json.loads(legacy.read_text())
        self.assertEqual(marker["schema_version"], 2)
        self.assertNotIn("targets", marker)
        # The old writer rejects this schema; the new reader follows only its own detailed record.
        legacy.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(installed_payload.read(self.ghost), detail)

    def test_ordinary_publish_keeps_active_cli_and_update_input(self):
        self.hold_lock()
        relationships = {str(self.home / "old-source" / "ledger"): str(self.home / "old-source")}
        installed_payload.update(self.ghost, {
            "installer": {"active_root": "/versions/first/core", "commit": "first"},
            "source": {"root": "/development", "remote": "/origin", "ref": "main",
                       "ledger_source_roots": relationships},
        })
        installed_payload.update(self.ghost, {
            "installer": {"commit": "candidate", "schema_version": 2},
            "source": {"commit": "candidate"},
            "targets": {"/new": _entry()},
        })
        record = installed_payload.read(self.ghost)
        self.assertEqual(record["installer"].get("active_root"), "/versions/first/core")
        self.assertEqual(record["source"]["root"], "/development")
        self.assertEqual(record["source"]["remote"], "/origin")
        self.assertEqual(record["source"]["ledger_source_roots"], relationships)
        installed_payload.update(self.ghost, {"source": {"ledger_source_roots": {}}})
        self.assertEqual(installed_payload.read(self.ghost)["source"],
                         dict(record["source"], ledger_source_roots={}))

    def test_ledger_source_roots_reject_invalid_path_maps_before_writing_or_reading(self):
        self.hold_lock()
        installed_payload.update(self.ghost, {"source": {"root": "/development"}})
        before = self.record.read_bytes()
        ledger, source = str(self.home / "ledger"), str(self.home / "source")
        invalid = (None, [], "bad", {"relative": source}, {ledger: "relative"},
                   {ledger: None}, {0: source}, {ledger + "/../ledger": source},
                   {ledger: source + "/."}, {ledger + "//child": source},
                   {ledger: source + "/"},
                   {ledger: {'source_root': source, 'hosts': None}},
                   {ledger: {'source_root': source, 'hosts': ['claude', 7]}},
                   {ledger: {'source_root': source, 'hosts': ['']}},
                   {ledger: {'source_root': 'relative', 'hosts': ['claude']}},
                   {ledger: {'source_root': source, 'hosts': ['claude'], 'extra': True}})
        for relationships in invalid:
            with self.subTest(relationships=relationships):
                with self.assertRaisesRegex(installed_payload.RecordError, "ledger_source_roots"):
                    installed_payload.update(self.ghost, {"source": {"ledger_source_roots": relationships}})
                self.assertEqual(self.record.read_bytes(), before)
                corrupted = json.loads(before)
                corrupted["source"]["ledger_source_roots"] = relationships
                self.record.write_text(json.dumps(corrupted), encoding="utf-8")
                try:
                    with self.assertRaisesRegex(installed_payload.RecordError, "ledger_source_roots"):
                        installed_payload.read(self.ghost)
                finally:
                    self.record.write_bytes(before)

    def test_ledger_source_relationships_accept_legacy_paths_and_host_scoped_facts(self):
        self.hold_lock()
        source = str(self.home / 'source')
        relationships = {str(self.home / 'legacy'): source,
                         str(self.home / 'uncertain'): {'source_root': source, 'hosts': []},
                         str(self.home / 'scoped'): {'source_root': source, 'hosts': ['claude', 'codex']}}
        installed_payload.update(self.ghost, {'source': {'ledger_source_roots': relationships}})
        self.assertEqual(installed_payload.read(self.ghost)['source']['ledger_source_roots'], relationships)

    def test_the_record_lives_in_the_ghost_root_and_reads_none_when_absent(self):
        self.assertEqual(installed_payload.path(self.ghost), self.record)
        self.assertIsNone(installed_payload.read(self.ghost))

    def test_update_writes_the_current_record_with_only_the_sections_it_was_given(self):
        self.hold_lock()
        target = str(self.home / ".claude" / "skills" / "alpha")
        written = installed_payload.update(self.ghost, {
            "targets": {target: _entry()},
            "source": {"root": "/src", "commit": "c0ffee", "dirty": "clean", "hooks_path": "hooks"},
        })
        on_disk = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(on_disk, written)
        self.assertEqual(installed_payload.read(self.ghost), on_disk)
        self.assertEqual(on_disk["schema_version"], 2)
        self.assertEqual(on_disk["targets"], {target: _entry()})
        self.assertEqual(on_disk["source"]["hooks_path"], "hooks")
        for absent in ("installer", "last_transaction", "addons", "adapters", "host_changes", "service"):
            self.assertNotIn(absent, on_disk)

    def test_update_changes_only_the_given_sections_and_target_paths(self):
        self.hold_lock()
        installed_payload.update(self.ghost, {
            "targets": {"/a": _entry(name="a"), "/b": _entry(name="b")},
            "installer": {"commit": "old", "schema_version": 1},
            "source": {"root": "/src", "commit": "old", "dirty": "clean", "hooks_path": "hooks"},
        })
        installed_payload.update(self.ghost, {"targets": {"/b": _entry(name="b", link_target="/new")},
                                              "installer": {"commit": "new", "schema_version": 1}})
        record = installed_payload.read(self.ghost)
        self.assertEqual(record["targets"]["/a"], _entry(name="a"))
        self.assertEqual(record["targets"]["/b"]["link_target"], "/new")
        self.assertEqual(record["installer"], {"commit": "new", "schema_version": 1})
        self.assertEqual(record["source"]["commit"], "old")

    def test_the_hosts_that_use_one_path_merge_into_one_entry(self):
        self.hold_lock()
        runtime = str(self.ghost / "runtime" / "current" / "_shared")
        installed_payload.update(self.ghost, {"targets": {runtime: _entry(kind="runtime", used_by=["codex"])}})
        installed_payload.update(self.ghost, {"targets": {runtime: _entry(kind="runtime", used_by=["claude"])}})
        self.assertEqual(installed_payload.read(self.ghost)["targets"][runtime]["used_by"], ["claude", "codex"])

    def test_update_replaces_the_file_through_a_temporary_file_in_the_same_folder(self):
        self.hold_lock()
        renames = []
        real_replace = os.replace

        def recording_replace(src, dst):
            renames.append((Path(src), Path(dst)))
            return real_replace(src, dst)

        with mock.patch.object(installed_payload.os, "replace", side_effect=recording_replace):
            installed_payload.update(self.ghost, {"targets": {"/a": _entry()}})
        record_renames = [(temporary, final) for temporary, final in renames if final.parent == self.ghost]
        self.assertEqual({final for _, final in record_renames},
                         {self.record, self.ghost / installed_payload.LEGACY_FILENAME})
        for temporary, final in record_renames:
            self.assertEqual(temporary.parent, self.ghost)
            self.assertNotEqual(temporary, final)
        self.assertEqual(sorted(p.name for p in self.ghost.iterdir()),
                         ["install.lock", "install.lock.guard", "installed-payload-v2.json", "installed-payload.json", "rollbacks"])

    def test_a_failed_write_keeps_the_previous_record_and_leaves_no_temporary_file(self):
        self.hold_lock()
        installed_payload.update(self.ghost, {"targets": {"/a": _entry()}})
        before = self.record.read_bytes()
        with mock.patch.object(installed_payload.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                installed_payload.update(self.ghost, {"targets": {"/b": _entry()}})
        self.assertEqual(self.record.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.ghost.iterdir()),
                         ["install.lock", "install.lock.guard", "installed-payload-v2.json", "installed-payload.json", "rollbacks"])

    def test_an_unknown_section_is_refused(self):
        self.hold_lock()
        with self.assertRaises(installed_payload.RecordError):
            installed_payload.update(self.ghost, {"host_changes": {}})
        self.assertFalse(self.record.exists())

    def test_an_unknown_schema_version_is_refused_by_read_and_update(self):
        self.hold_lock()
        self.record.write_text(json.dumps({"schema_version": 3, "targets": {}}), encoding="utf-8")
        with self.assertRaisesRegex(installed_payload.RecordError, "schema_version"):
            installed_payload.read(self.ghost)
        with self.assertRaises(installed_payload.RecordError):
            installed_payload.update(self.ghost, {"targets": {"/a": _entry()}})
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8"))["schema_version"], 3)
        self.record.write_text("{broken", encoding="utf-8")
        with self.assertRaises(installed_payload.RecordError):
            installed_payload.read(self.ghost)


class ReleaseTargetTests(RecordCase):
    def setUp(self):
        super().setUp()
        self.destination = (self.home / "alpha").as_posix()

    def test_record_lookup_uses_the_published_destination_spelling(self):
        import install_transaction
        destination = PureWindowsPath(r'C:\skills\alpha')
        original = self.home / 'old'
        fixture_symlink(original, 'expected')
        targets = {destination.as_posix(): _entry(link_target='expected')}
        self.assertIsNone(install_transaction._original_cleanup_reason(original, {'dest': destination}, {'targets': targets}))
        native = {str(destination): _entry(link_target='expected')}
        self.assertIsNone(install_transaction._original_cleanup_reason(original, {'dest': destination}, {'targets': native}))

    def release(self, destination=None, provider="core", platform="codex"):
        if destination is None:
            destination = self.destination
        self.assertTrue(callable(getattr(installed_payload, "release_target", None)),
                        "installed_payload must own removal of a confirmed host reference")
        return installed_payload.release_target(self.ghost, destination=destination,
                                                provider=provider, platform=platform)

    def test_releasing_one_host_preserves_other_hosts_targets_and_sections(self):
        self.hold_lock()
        record = {
            "schema_version": 2,
            "targets": {
                self.destination: _entry(used_by=["claude", "codex"]),
                self.destination + "bet": _entry(),
                "/runtime/_shared": _entry(kind="runtime", used_by=["codex"]),
                "/addon": _entry(provider="addon-x", used_by=["codex"]),
            },
            "service": {"runtime_root": "/runtime/_shared", "preserved": True},
            "last_transaction": {"rollback_dir": "/rollbacks/old"},
        }
        self.record.write_text(json.dumps(record), encoding="utf-8")
        rollback = self.home / "saved-record.json"
        rollback.write_bytes(self.record.read_bytes())
        saved = rollback.read_bytes()
        expected = json.loads(json.dumps(record))
        expected["targets"][self.destination]["used_by"] = ["claude"]

        self.assertEqual(self.release(), expected)
        self.assertEqual(json.loads(self.record.read_text()), expected)
        after = self.record.read_bytes()
        self.assertEqual(self.release(), expected)
        self.assertEqual(self.record.read_bytes(), after)
        self.assertEqual(rollback.read_bytes(), saved)

    def test_releasing_the_last_host_removes_only_the_exact_provider_and_path(self):
        self.hold_lock()
        installed_payload.update(self.ghost, {"targets": {
            self.destination: _entry(used_by=["codex"]),
            self.destination + "/child": _entry(used_by=["codex"]),
            self.destination + "bet": _entry(used_by=["codex"]),
        }})
        before = self.record.read_bytes()
        self.release(provider="addon-x")
        self.release(destination=self.home / "missing")
        self.assertEqual(self.record.read_bytes(), before)
        self.release()
        expected = {self.destination + "/child": _entry(used_by=["codex"]),
                    self.destination + "bet": _entry(used_by=["codex"])}
        self.assertEqual(installed_payload.read(self.ghost)["targets"], expected)
        after = self.record.read_bytes()
        self.release()
        self.assertEqual(self.record.read_bytes(), after)

    def test_missing_record_stays_missing(self):
        self.hold_lock()
        self.assertIsNone(self.release())
        self.assertFalse(self.record.exists())

    def test_release_requires_the_install_lock(self):
        with self.assertRaises(installed_payload.NotLockHolder):
            self.release()
        self.assertFalse(self.record.exists())

    def test_malformed_records_and_selected_entries_are_preserved_and_reported(self):
        self.hold_lock()
        values = ["{broken", "[]", '{"schema_version": 3, "targets": {}}',
                  '{"schema_version": 1, "targets": []}']
        for entry in (None, {}, _entry(used_by="codex"), _entry(used_by=[42]), _entry(provider=None)):
            values.append(json.dumps({"schema_version": 1, "targets": {self.destination: entry}}))
        for raw in values:
            with self.subTest(raw=raw):
                self.record.write_text(raw, encoding="utf-8")
                before = self.record.read_bytes()
                with self.assertRaises(installed_payload.RecordError):
                    self.release()
                self.assertEqual(self.record.read_bytes(), before)

    def test_failed_release_write_keeps_record_and_can_be_retried(self):
        self.hold_lock()
        installed_payload.update(self.ghost, {"targets": {self.destination: _entry(used_by=["codex"])}})
        before = self.record.read_bytes()
        with mock.patch.object(installed_payload.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.release()
        self.assertEqual(self.record.read_bytes(), before)
        self.assertFalse(list(self.ghost.glob(".*.tmp")))
        self.release()
        self.assertEqual(installed_payload.read(self.ghost)["targets"], {})


class LockOwnerTests(RecordCase):
    def test_update_without_the_install_lock_is_refused(self):
        with self.assertRaises(installed_payload.NotLockHolder):
            installed_payload.update(self.ghost, {"targets": {"/a": _entry()}})
        (self.ghost / "install.lock").write_text(json.dumps({"owner": "other", "pid": 424242}), encoding="utf-8")
        with self.assertRaises(installed_payload.NotLockHolder):
            installed_payload.update(self.ghost, {"targets": {"/a": _entry()}})
        (self.ghost / "install.lock").write_text("{broken", encoding="utf-8")
        with self.assertRaises(installed_payload.NotLockHolder):
            installed_payload.update(self.ghost, {"targets": {"/a": _entry()}})
        self.assertFalse(self.record.exists())

    def test_a_child_of_the_lock_holder_may_write(self):
        (self.ghost / "install.lock").write_text(json.dumps({"owner": "installer", "pid": os.getppid()}),
                                                 encoding="utf-8")
        installed_payload.update(self.ghost, {"targets": {"/a": _entry()}})
        self.assertIn("/a", installed_payload.read(self.ghost)["targets"])

    def test_restore_puts_back_a_saved_copy_or_removes_a_record_that_did_not_exist(self):
        self.hold_lock()
        installed_payload.update(self.ghost, {"targets": {"/a": _entry()}})
        saved = self.home / "saved.json"
        saved.write_bytes(self.record.read_bytes())
        installed_payload.update(self.ghost, {"targets": {"/b": _entry()}})
        installed_payload.restore(self.ghost, saved)
        self.assertEqual(self.record.read_bytes(), saved.read_bytes())
        installed_payload.restore(self.ghost, None)
        self.assertFalse(self.record.exists())
        installed_payload.restore(self.ghost, None)
        self.assertFalse(self.record.exists())

    def test_restore_without_the_install_lock_is_refused(self):
        saved = self.home / "saved.json"
        saved.write_text(json.dumps({"schema_version": 1, "targets": {}}), encoding="utf-8")
        with self.assertRaises(installed_payload.NotLockHolder):
            installed_payload.restore(self.ghost, saved)
        self.assertFalse(self.record.exists())


class MigrationTests(RecordCase):
    """A home that only the earlier installer wrote: install-state, markers, snapshot and sidecars."""

    def setUp(self):
        import install_transaction
        super().setUp()
        self.claude_skills = self.home / ".claude" / "skills"
        self.codex_skills = self.home / ".agents" / "skills"
        self.source = self.home / "src"
        for name in ("_shared", "alpha", "beta"):
            (self.source / name).mkdir(parents=True)
            (self.source / name / "SKILL.md").write_text(name, encoding="utf-8")
        self.addon = self.home / "addon-src" / "noop"
        self.addon.mkdir(parents=True)
        self.claude_skills.mkdir(parents=True)
        for name in ("_shared", "alpha"):
            install_transaction._create_directory_link(self.source / name, self.claude_skills / name)
        install_transaction._create_directory_link(self.addon, self.claude_skills / "noop")
        for name in ("_shared", "alpha", "beta", "noop"):
            (self.codex_skills / name).mkdir(parents=True)
            (self.codex_skills / name / "SKILL.md").write_text(f"{name} as installed", encoding="utf-8")
        self.command = self.home / ".claude" / "commands" / "noopcmd.md"
        self.command.parent.mkdir(parents=True)
        self.command.write_text("command", encoding="utf-8")
        self.write_state("claude", "2026-10-01T00:00:00+00:00", "aaa111", [
            self.state_target("_shared", self.source / "_shared", self.claude_skills / "_shared", "symlink"),
            self.state_target("alpha", self.source / "alpha", self.claude_skills / "alpha", "symlink"),
            dict(self.state_target("noop", self.addon, self.claude_skills / "noop", "symlink"),
                 addon_id="noop", owner="addon", origin="local"),
            self.state_target("noopcmd", self.addon, self.command, "copy"),
            self.state_target("gone", self.source / "gone", self.claude_skills / "gone", "missing"),
        ], hook_after="hooks")
        self.write_state("codex", "2026-10-02T00:00:00+00:00", "bbb222", [
            self.state_target("_shared", self.source / "_shared", self.codex_skills / "_shared", "copy"),
            self.state_target("alpha", self.source / "alpha", self.codex_skills / "alpha", "copy"),
            self.state_target("beta", self.source / "beta", self.codex_skills / "beta", "copy-fallback"),
            self.state_target("noop", self.addon, self.codex_skills / "noop", "copy"),
            self.state_target("stop", self.addon, self.codex_skills / "noop" / "adapters" / "stop.py", "copy"),
        ])
        self.marker = self.codex_skills / "_shared" / ".ghost-alice-install.json"
        self.marker.write_text(json.dumps({
            "schema_version": 1, "managed_by": "Ghost-ALICE", "asset_id": "_shared", "install_mode": "copy",
            "content_hashes": {"SKILL.md": _hex(b"_shared from the marker")}}), encoding="utf-8")
        self.snapshot = self.ghost / "pending-merges" / "codex" / "snapshot.json"
        self.snapshot.parent.mkdir(parents=True)
        alpha_file = str(self.codex_skills / "alpha" / "SKILL.md")
        self.snapshot.write_text(json.dumps({"version": 2, "files": {
            alpha_file: _hex(b"alpha from the snapshot"),
            str(self.codex_skills / "alpha" / "references" / "deep.md"): _hex(b"deep"),
            str(self.codex_skills / "alphabet" / "SKILL.md"): _hex(b"another folder"),
        }}), encoding="utf-8")
        self.write_sidecar("claude", "noop", [
            {"kind": "skill", "name": "noop", "target": str(self.claude_skills / "noop"), "install_mode": "symlink"},
            {"kind": "command", "name": "noopcmd", "target": str(self.command), "install_mode": "copy"},
        ])
        self.write_sidecar("codex", "noop", [
            {"kind": "skill", "name": "noop", "target": str(self.codex_skills / "noop"), "install_mode": "copy"},
            {"kind": "adapter", "name": "stop", "target": str(self.codex_skills / "noop" / "adapters" / "stop.py"),
             "install_mode": "copy"},
        ])

    @staticmethod
    def state_target(name, source, dest, mode):
        return {"target_name": name, "source_path": Path(source).as_posix(), "dest_path": Path(dest).as_posix(),
                "install_mode": mode, "target_tree_hash": "old-hash", "managed_markers": [],
                "installed_at": "2026-10-01T00:00:00+00:00"}

    def write_state(self, host, installed_at, head, targets, hook_after=None):
        changes = []
        if hook_after:
            changes.append({"kind": "source_repo_hook_path", "after": hook_after})
        state = {"schema_version": 1, "platform": host, "installed_at": installed_at,
                 "source_root": self.source.as_posix(), "source_branch": "main", "source_head": head,
                 "source_dirty_state": "clean", "targets": targets, "system_env_changes": changes}
        path = self.ghost / "install-state" / f"{host}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")

    def write_sidecar(self, host, addon_id, provided):
        path = self.ghost / "addons" / host / f"{addon_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema_version": "1.0", "addon_id": addon_id, "platform": host,
                                    "provided": provided}), encoding="utf-8")

    def old_records(self) -> dict[Path, bytes]:
        paths = [*(self.ghost / "install-state").glob("*.json"), self.marker, self.snapshot,
                 *(self.ghost / "addons").rglob("*.json")]
        return {path: path.read_bytes() for path in paths}

    def migrate(self):
        return installed_payload.migrate(self.ghost, ("claude", "codex"), installer_commit="ccc333")

    def test_migration_builds_one_entry_per_installed_path_from_the_earlier_records(self):
        self.hold_lock()
        before = self.old_records()
        summary = self.migrate()
        record = installed_payload.read(self.ghost)
        targets = record["targets"]
        self.assertEqual(sorted(targets), sorted(p.as_posix() for p in (
            self.claude_skills / "_shared", self.claude_skills / "alpha", self.claude_skills / "noop", self.command,
            self.codex_skills / "_shared", self.codex_skills / "alpha", self.codex_skills / "beta",
            self.codex_skills / "noop")))
        self.assertEqual(summary, {"targets": 8, "migrated": 5, "unknown": 3})
        # The earlier records stay byte-for-byte as they were.
        self.assertEqual(self.old_records(), before)
        self.assertEqual(record["schema_version"], 2)
        self.assertEqual(record["installer"], {"commit": "ccc333", "schema_version": 2})
        # The latest install-state names the source.
        self.assertEqual(record["source"], {"root": self.source.as_posix(), "commit": "bbb222", "dirty": "clean"})
        for absent in ("last_transaction", "addons", "adapters", "host_changes", "service"):
            self.assertNotIn(absent, record)

    def test_a_link_records_where_it_points_now(self):
        self.hold_lock()
        self.migrate()
        entry = installed_payload.read(self.ghost)["targets"][(self.claude_skills / "alpha").as_posix()]
        self.assertEqual(entry, {
            "name": "alpha", "kind": "skill", "mode": "link", "provider": "core",
            "source": (self.source / "alpha").as_posix(), "source_commit": "aaa111", "used_by": ["claude"],
            "link_target": os.readlink(self.claude_skills / "alpha"), "installed_at": "2026-10-01T00:00:00+00:00",
            "baseline": "migrated"})
        self.assertEqual(installed_payload.read(self.ghost)["targets"][(self.claude_skills / "_shared").as_posix()]
                         ["kind"], "support")

    def test_a_copy_takes_its_baseline_from_the_marker_then_the_snapshot_then_nothing(self):
        self.hold_lock()
        self.migrate()
        targets = installed_payload.read(self.ghost)["targets"]
        shared = targets[(self.codex_skills / "_shared").as_posix()]
        self.assertEqual((shared["mode"], shared["kind"], shared["baseline"]), ("copy", "support", "migrated"))
        self.assertEqual(shared["files"], {"SKILL.md": "sha256:" + _hex(b"_shared from the marker")})
        alpha = targets[(self.codex_skills / "alpha").as_posix()]
        self.assertEqual(alpha["baseline"], "migrated")
        self.assertEqual(alpha["files"], {"SKILL.md": "sha256:" + _hex(b"alpha from the snapshot"),
                                          "references/deep.md": "sha256:" + _hex(b"deep")})
        # No earlier fingerprint: the current files are never adopted as the baseline.
        beta = targets[(self.codex_skills / "beta").as_posix()]
        self.assertEqual((beta["mode"], beta["baseline"]), ("copy", "unknown"))
        self.assertNotIn("files", beta)

    def test_the_provider_comes_from_the_install_state_or_a_sidecar(self):
        self.hold_lock()
        self.migrate()
        targets = installed_payload.read(self.ghost)["targets"]
        self.assertEqual(targets[(self.claude_skills / "noop").as_posix()]["provider"], "addon:noop")
        self.assertEqual(targets[(self.codex_skills / "noop").as_posix()]["provider"], "addon:noop")
        command = targets[self.command.as_posix()]
        self.assertEqual((command["provider"], command["kind"], command["mode"]), ("addon:noop", "command", "copy"))
        self.assertEqual(targets[(self.codex_skills / "alpha").as_posix()]["provider"], "core")
        # An adapter script is not an install location of its own, and a missing target was never installed.
        self.assertNotIn((self.codex_skills / "noop" / "adapters" / "stop.py").as_posix(), targets)
        self.assertNotIn((self.claude_skills / "gone").as_posix(), targets)

    def test_hosts_that_share_a_path_share_one_entry(self):
        self.hold_lock()
        shared_dir = self.home / "shared-skills" / "alpha"
        shared_dir.mkdir(parents=True)
        for host in ("claude", "codex"):
            state = json.loads((self.ghost / "install-state" / f"{host}.json").read_text(encoding="utf-8"))
            state["targets"] = [self.state_target("alpha", self.source / "alpha", shared_dir, "copy")]
            (self.ghost / "install-state" / f"{host}.json").write_text(json.dumps(state), encoding="utf-8")
        self.migrate()
        targets = installed_payload.read(self.ghost)["targets"]
        self.assertEqual(list(targets), [shared_dir.as_posix()])
        self.assertEqual(targets[shared_dir.as_posix()]["used_by"], ["claude", "codex"])

    def test_migration_runs_once_and_only_over_an_earlier_install(self):
        self.hold_lock()
        self.assertIsNotNone(self.migrate())
        written = self.record.read_bytes()
        self.assertIsNone(self.migrate())
        self.assertEqual(self.record.read_bytes(), written)
        self.record.unlink()
        (self.ghost / installed_payload.LEGACY_FILENAME).unlink()
        for state in (self.ghost / "install-state").glob("*.json"):
            state.unlink()
        self.assertIsNone(self.migrate())
        self.assertFalse(self.record.exists())

    def test_a_record_that_no_installer_wrote_still_takes_the_inventories(self):
        self.hold_lock()
        # A service registration can write the record of the current form before an installer has read the inventories.
        installed_payload.update(self.ghost, {"targets": {}})
        self.assertNotIn("installer", installed_payload.read(self.ghost))
        self.assertIsNotNone(self.migrate())
        record = installed_payload.read(self.ghost)
        self.assertTrue(record["targets"] and "installer" in record)
        # An installer has written the record now, so an inventory that comes back later is not taken again.
        written = self.record.read_bytes()
        self.assertIsNone(self.migrate())
        self.assertEqual(self.record.read_bytes(), written)

    def test_install_states_with_unusual_install_times_still_name_the_source(self):
        # A time without an offset counts as UTC, and a value that is not a time counts as the earliest.
        self.hold_lock()
        for claude_time, codex_time in (("2026-10-01T00:00:00", "2026-10-03T00:00:00+00:00"),
                                        ("not a time", "2026-10-03T00:00:00+00:00"),
                                        ("2026-10-01T00:00:00+09:00", "2026-10-03T00:00:00")):
            with self.subTest(claude=claude_time, codex=codex_time):
                for name in installed_payload.RECORD_FILENAMES:
                    (self.ghost / name).unlink(missing_ok=True)
                for host, installed_at in (("claude", claude_time), ("codex", codex_time)):
                    state_file = self.ghost / "install-state" / f"{host}.json"
                    state = json.loads(state_file.read_text(encoding="utf-8"))
                    state["installed_at"] = installed_at
                    state_file.write_text(json.dumps(state), encoding="utf-8")
                self.migrate()
                self.assertEqual(installed_payload.read(self.ghost)["source"]["commit"], "bbb222")

    def test_a_saved_package_is_not_recorded_as_the_development_root(self):
        import install_transaction
        self.hold_lock()
        state_file = self.ghost / "install-state" / "codex.json"
        linked = self.ghost.parent / "linked"
        install_transaction._create_directory_link(self.ghost, linked)
        for source_root, recorded in ((self.ghost / "versions" / ("0" * 64) / "core", None),
                                      (linked / "versions" / ("0" * 64) / "core", None), (self.source, self.source.as_posix())):
            with self.subTest(source_root=source_root):
                for name in installed_payload.RECORD_FILENAMES:
                    (self.ghost / name).unlink(missing_ok=True)
                state = json.loads(state_file.read_text(encoding="utf-8"))
                state_file.write_text(json.dumps(dict(state, source_root=source_root.as_posix())), encoding="utf-8")
                self.migrate()
                self.assertEqual(installed_payload.read(self.ghost).get("source", {}).get("root"), recorded)

    def test_an_unreadable_install_state_contributes_no_entries(self):
        self.hold_lock()
        (self.ghost / "install-state" / "claude.json").write_text("{broken", encoding="utf-8")
        summary = self.migrate()
        targets = installed_payload.read(self.ghost)["targets"]
        self.assertEqual(summary["targets"], 4)
        self.assertTrue(all("codex" in entry["used_by"] for entry in targets.values()))

    def test_invalid_row_disqualifies_the_whole_host_inventory(self):
        self.hold_lock()
        path = self.ghost / 'install-state' / 'claude.json'
        old = json.loads(path.read_text())
        old['targets'].append({'dest_path': '/unknown'})
        path.write_text(json.dumps(old))
        self.migrate()
        record = installed_payload.read(self.ghost)
        self.assertEqual({host for row in record['targets'].values() for host in row['used_by']}, {'codex'})
        self.assertEqual(json.loads(path.read_text()), old)

    def test_inventories_that_cannot_be_read_leave_the_migration_open(self):
        self.hold_lock()
        states = {path: path.read_text(encoding="utf-8") for path in (self.ghost / "install-state").glob("*.json")}
        # The second form is what a failed first installation leaves: observations without a target.
        for content in ("{broken", json.dumps({"schema_version": 1, "targets": [], "partial_failure": True})):
            with self.subTest(content=content):
                for path in states:
                    path.write_text(content, encoding="utf-8")
                self.assertIsNone(self.migrate())
                self.assertFalse(self.record.exists())
        for path, text in states.items():
            path.write_text(text, encoding="utf-8")
        self.assertTrue(self.migrate()["targets"])

    def test_schema_1_targets_are_carried_without_a_readable_inventory(self):
        self.hold_lock()
        (self.ghost / installed_payload.LEGACY_FILENAME).write_text(
            json.dumps({"schema_version": 1, "targets": {"/old": _entry()}}), encoding="utf-8")
        for path in (self.ghost / "install-state").glob("*.json"):
            path.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.migrate()["targets"], 1)
        self.assertEqual(list(installed_payload.read(self.ghost)["targets"]), ["/old"])

    def test_migration_writes_only_under_the_install_lock(self):
        with self.assertRaises(installed_payload.NotLockHolder):
            self.migrate()
        self.assertFalse(self.record.exists())


def _service(home: Path, **overrides) -> dict:
    runtime = home / ".ghost-alice/runtime/current"
    state = home / ".ghost-alice/context-gateway"
    section = {"label": "org.ghost-alice.context-gateway", "runtime_root": str(runtime),
               "program": str(runtime / "_shared/context_gateway.py"),
               "launch_agent": str(home / "Library/LaunchAgents/org.ghost-alice.context-gateway.plist"),
               "launch_agent_digest": "sha256:" + "a" * 64,
               "state_path": str(state / "state.json"), "state_digest": "sha256:" + "b" * 64,
               "config_path": str(home / ".codex/config.toml"), "config_block_digest": "sha256:" + "c" * 64,
               "config_backup": str(state / "backups/x-config.toml"),
               "registered_at": "2026-10-20T00:00:00+00:00", "restarted_at": "2026-10-20T01:00:00+00:00",
               "listener_ready": True}
    section.update(overrides)
    return section


class ServiceSectionTests(RecordCase):
    """The `service` section: the registered gateway's code root, its three service files and their fingerprints."""

    def test_service_is_a_record_section_written_and_validated_by_update(self):
        self.hold_lock()
        self.assertIn("service", installed_payload.SECTIONS)
        installed_payload.update(self.ghost, {"targets": {"/a": _entry()}})
        written = installed_payload.update(self.ghost, {"service": _service(self.home)})
        self.assertEqual(written["service"], _service(self.home))
        record = installed_payload.read(self.ghost)
        self.assertEqual(record["service"], _service(self.home))
        self.assertEqual(record["targets"], {"/a": _entry()})

    def test_a_service_section_missing_a_key_or_with_a_wrong_value_is_refused(self):
        self.hold_lock()
        for key in installed_payload.SERVICE_KEYS:
            with self.subTest(missing=key):
                section = _service(self.home)
                del section[key]
                with self.assertRaises(installed_payload.RecordError):
                    installed_payload.update(self.ghost, {"service": section})
        for key, value in (("runtime_root", "relative/path"), ("launch_agent_digest", "sha256:short"),
                           ("listener_ready", "yes"), ("label", ""), ("program", str(self.home / "outside/context_gateway.py"))):
            with self.subTest(key=key):
                with self.assertRaises(installed_payload.RecordError):
                    installed_payload.update(self.ghost, {"service": _service(self.home, **{key: value})})
        self.assertFalse(self.record.exists())

    def test_digests_that_are_not_recorded_yet_and_a_restart_that_did_not_happen_are_none(self):
        self.hold_lock()
        section = _service(self.home, config_block_digest=None, config_backup=None, restarted_at=None, listener_ready=False)
        installed_payload.update(self.ghost, {"service": section})
        self.assertEqual(installed_payload.read(self.ghost)["service"], section)

    def test_service_none_deletes_the_section(self):
        self.hold_lock()
        installed_payload.update(self.ghost, {"targets": {"/a": _entry()}, "service": _service(self.home)})
        installed_payload.update(self.ghost, {"service": None})
        record = installed_payload.read(self.ghost)
        self.assertNotIn("service", record)
        self.assertEqual(record["targets"], {"/a": _entry()})
        installed_payload.update(self.ghost, {"service": None})
        self.assertNotIn("service", installed_payload.read(self.ghost))

    def test_only_the_service_section_may_be_none(self):
        self.hold_lock()
        with self.assertRaises(installed_payload.RecordError):
            installed_payload.update(self.ghost, {"source": None})


class LatestTargetTests(unittest.TestCase):
    """`latest_target`: the target of a kind and name that the latest publish wrote."""

    def runtime(self, installed_at):
        entry = _entry(name="_shared", kind="runtime", mode="copy", installed_at=installed_at, files={})
        del entry["link_target"]
        return entry

    def test_the_latest_publish_wins_whatever_the_key_order(self):
        for first, last, expected in (("2026-10-19T00:00:00+00:00", "2026-10-20T00:00:00+00:00", "/z/_shared"),
                                      ("2026-10-20T00:00:00+00:00", "2026-10-19T00:00:00+00:00", "/a/_shared")):
            with self.subTest(first=first):
                record = {"targets": {"/a/_shared": self.runtime(first), "/z/_shared": self.runtime(last),
                                      "/m/alpha": _entry(installed_at="2026-10-22T00:00:00+00:00")}}
                key, entry = installed_payload.latest_target(record, kind="runtime", name="_shared")
                self.assertEqual(key, expected)
                self.assertIs(entry, record["targets"][expected])

    def test_a_time_without_an_offset_counts_as_utc_and_a_value_that_is_not_a_time_as_the_earliest(self):
        record = {"targets": {"/a/_shared": self.runtime("2026-10-20T09:00:00+09:00"),
                              "/b/_shared": self.runtime("2026-10-20T01:00:00"),
                              "/c/_shared": self.runtime("not a time")}}
        self.assertEqual(installed_payload.latest_target(record, kind="runtime", name="_shared")[0], "/b/_shared")

    def test_no_matching_target_is_none(self):
        self.assertIsNone(installed_payload.latest_target({"targets": {"/a": _entry()}}, kind="runtime", name="_shared"))
        self.assertIsNone(installed_payload.latest_target({}, kind="runtime", name="_shared"))


class ServiceMigrationTests(RecordCase):
    """`migrate_service` builds the `service` section once from the gateway's installation receipt and binding."""

    def setUp(self):
        super().setUp()
        self.runtime_root = self.ghost / "runtime" / "current"
        self.shared = self.runtime_root / "_shared"
        self.companion = self.runtime_root / "session-intent-analyzer" / "scripts" / "session_intent_ledger.py"
        self.codex_shared = self.home / ".agents" / "skills" / "_shared"
        self.state_dir = self.ghost / "context-gateway"
        self.agent = self.home / "Library" / "LaunchAgents" / "org.ghost-alice.context-gateway.plist"
        self.config = self.home / ".codex" / "config.toml"
        self.receipt = self.state_dir / "installation.json"
        self.binding = self.ghost / "context-gateway-binding.json"
        self.state_dir.mkdir(parents=True)
        self.companion_digest = "sha256:" + _hex(b"companion bytes")
        self.checkout = self.home / "src/checkout"
        receipt = {"schema_version": "context-gateway-installation.v1", "status": "installed",
                   "observed_at": "2026-10-14T10:00:00+00:00", "source_root": str(self.checkout),
                   "files": {str(self.shared / "context_gateway.py"): "sha256:" + _hex(b"gateway"),
                             str(self.codex_shared / "context_gateway.py"): "sha256:" + _hex(b"gateway"),
                             str(self.companion): self.companion_digest},
                   "provider": "ghost_alice_context", "service": "org.ghost-alice.context-gateway",
                   "launch_agent": str(self.agent), "config_path": str(self.config),
                   "runtime_shared_dir": str(self.shared), "shared_dirs": [str(self.shared), str(self.codex_shared)],
                   "ledger_root": str(self.home / "ledger"), "state_path": str(self.state_dir / "state.json"),
                   "state_digest": "sha256:" + _hex(b"state"), "launch_agent_digest": "sha256:" + _hex(b"agent"),
                   "config_backup": str(self.state_dir / "backups" / "20261014T100000000000Z-config.toml"),
                   "installed_config_digest": "sha256:" + _hex(b"config"), "listener_ready": True,
                   "existing_native_process_adoption": "unverified"}
        self.receipt.write_text(json.dumps(receipt), encoding="utf-8")
        self.binding.write_text(json.dumps({"schema_version": "context-gateway-binding.v1",
                                            "installation_path": str(self.receipt),
                                            "installation_digest": "sha256:" + _hex(self.receipt.read_bytes())}),
                                encoding="utf-8")
        self.runtime_entry = _entry(name="_shared", kind="runtime", mode="copy", used_by=["claude", "codex"],
                                    source=str(self.checkout / "_shared"), source_commit="abc123",
                                    files={"context_gateway.py": "sha256:" + _hex(b"gateway")})
        del self.runtime_entry["link_target"]

    def expected_service(self) -> dict:
        return {"label": "org.ghost-alice.context-gateway", "runtime_root": str(self.runtime_root),
                "program": str(self.shared / "context_gateway.py"), "launch_agent": str(self.agent),
                "launch_agent_digest": "sha256:" + _hex(b"agent"), "state_path": str(self.state_dir / "state.json"),
                "state_digest": "sha256:" + _hex(b"state"), "config_path": str(self.config),
                "config_block_digest": None,
                "config_backup": str(self.state_dir / "backups" / "20261014T100000000000Z-config.toml"),
                "registered_at": "2026-10-14T10:00:00+00:00", "restarted_at": None, "listener_ready": True}

    def old_files(self) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in (self.receipt, self.binding)}

    def test_service_migration_interrupted_between_record_files_recovers_original_schema(self):
        import install_transaction
        self.hold_lock()
        legacy = self.ghost / installed_payload.LEGACY_FILENAME
        original = json.dumps({"schema_version": 1, "targets": {str(self.shared): self.runtime_entry}}).encode()
        legacy.write_bytes(original)
        write = installed_payload._write

        def interrupt_notice(path, data):
            if path == legacy:
                raise KeyboardInterrupt
            return write(path, data)

        with mock.patch.object(installed_payload, "_write", side_effect=interrupt_notice):
            with self.assertRaises(KeyboardInterrupt):
                installed_payload.migrate_service(self.ghost)
        self.assertTrue(self.record.exists())
        pending = install_transaction.unfinished(self.ghost)
        self.assertEqual(len(pending), 1)
        install_transaction.recover(self.ghost, pending[0])
        self.assertFalse(self.record.exists())
        self.assertEqual(legacy.read_bytes(), original)
        installed_payload.migrate_service(self.ghost)
        self.assertEqual(installed_payload.read(self.ghost)["service"], self.expected_service())

    def test_the_receipt_becomes_the_service_section_once_and_stays_as_it_is(self):
        self.hold_lock()
        installed_payload.update(self.ghost, {"targets": {str(self.shared): self.runtime_entry}})
        before = self.old_files()
        summary = installed_payload.migrate_service(self.ghost)
        self.assertEqual(summary, {"label": "org.ghost-alice.context-gateway", "companions": 1})
        record = installed_payload.read(self.ghost)
        self.assertEqual(record["service"], self.expected_service())
        self.assertEqual(self.old_files(), before)
        written = self.record.read_bytes()
        self.assertIsNone(installed_payload.migrate_service(self.ghost))
        self.assertEqual(self.record.read_bytes(), written)

    def test_failed_schema_restore_stops_the_install_command(self):
        import install_transaction
        self.hold_lock()
        legacy = self.ghost / installed_payload.LEGACY_FILENAME
        legacy.write_text(json.dumps({"schema_version": 1, "targets": {str(self.shared): self.runtime_entry}}))
        write = installed_payload._write

        def fail_notice(path, data):
            if path == legacy:
                raise OSError("notice is read-only")
            return write(path, data)

        with mock.patch.object(installed_payload, "_write", side_effect=fail_notice), \
                mock.patch.object(install_transaction.Journal, "restore_record", side_effect=OSError("restore failed")):
            with self.assertRaisesRegex(install_transaction.InstallTransactionError, "restore failed"):
                installed_payload.migrate_service(self.ghost)
        self.assertEqual(len(install_transaction.unfinished(self.ghost)), 1)

    def test_direct_gateway_lock_restores_interrupted_record_before_a_new_write(self):
        import context_gateway_platform
        import install_transaction
        legacy = self.ghost / installed_payload.LEGACY_FILENAME
        legacy.write_text(json.dumps({"schema_version": 1, "targets": {str(self.shared): self.runtime_entry}}))
        write = installed_payload._write

        def interrupt_notice(path, data):
            if path == legacy:
                raise KeyboardInterrupt
            return write(path, data)

        with context_gateway_platform.operation_lock(self.home):
            with mock.patch.object(installed_payload, "_write", side_effect=interrupt_notice):
                with self.assertRaises(KeyboardInterrupt):
                    installed_payload.migrate_service(self.ghost)
        with context_gateway_platform.operation_lock(self.home):
            self.assertEqual(install_transaction.unfinished(self.ghost), [])
            self.assertNotIn("service", installed_payload.read(self.ghost))
            installed_payload.update(self.ghost, {"source": {"root": "/new-success"}})
        self.assertEqual(install_transaction.unfinished(self.ghost), [])
        self.assertEqual(installed_payload.read(self.ghost)["source"]["root"], "/new-success")

    def test_windows_companion_migration_reads_native_keys_and_writes_posix_keys(self):
        shared = PureWindowsPath(r"C:\runtime\_shared")
        companion = shared.parent / "scripts" / "ledger.py"
        receipt = {"files": {str(companion): self.companion_digest}, "observed_at": "2026-10-14T10:00:00+00:00"}
        with mock.patch.object(installed_payload, "Path", PureWindowsPath):
            for key in (str(shared), shared.as_posix()):
                with self.subTest(shared=key):
                    targets = {key: self.runtime_entry}
                    found = installed_payload._companions(receipt, targets, shared)
                    self.assertEqual(list(found), [companion.as_posix()])
                    self.assertEqual(found[companion.as_posix()]["used_by"], ["claude", "codex"])
                    for existing in (str(companion), companion.as_posix()):
                        with self.subTest(existing=existing):
                            recorded = {**targets, existing: {"baseline": "recorded"}}
                            self.assertEqual(installed_payload._companions(receipt, recorded, shared), {})

    def test_the_companion_the_receipt_lists_becomes_a_runtime_target(self):
        self.hold_lock()
        installed_payload.update(self.ghost, {"targets": {str(self.shared): self.runtime_entry}})
        installed_payload.migrate_service(self.ghost)
        targets = installed_payload.read(self.ghost)["targets"]
        self.assertEqual(targets[self.companion.as_posix()], {
            "name": "session-intent-analyzer/scripts/session_intent_ledger.py", "kind": "runtime", "mode": "copy",
            "provider": "core", "source": str(self.checkout / "session-intent-analyzer/scripts/session_intent_ledger.py"),
            "source_commit": "unknown", "used_by": ["claude", "codex"], "files": {".": self.companion_digest},
            "installed_at": "2026-10-14T10:00:00+00:00", "baseline": "migrated"})
        # The Codex copy the receipt also lists is a Codex install target, not a runtime target.
        self.assertEqual(sorted(targets), sorted([str(self.shared), self.companion.as_posix()]))
        self.assertEqual(targets[str(self.shared)], self.runtime_entry)

    def test_a_companion_already_recorded_by_a_publish_is_kept(self):
        self.hold_lock()
        recorded = dict(self.runtime_entry, name="session-intent-analyzer/scripts/session_intent_ledger.py",
                        files={".": "sha256:" + _hex(b"published later")})
        installed_payload.update(self.ghost, {"targets": {str(self.shared): self.runtime_entry,
                                                          str(self.companion): recorded}})
        summary = installed_payload.migrate_service(self.ghost)
        self.assertEqual(summary["companions"], 0)
        self.assertEqual(installed_payload.read(self.ghost)["targets"][str(self.companion)], recorded)

    def test_without_a_runtime_target_the_companion_is_not_added(self):
        self.hold_lock()
        installed_payload.update(self.ghost, {"targets": {"/a": _entry()}})
        summary = installed_payload.migrate_service(self.ghost)
        self.assertEqual(summary["companions"], 0)
        record = installed_payload.read(self.ghost)
        self.assertEqual(record["service"], self.expected_service())
        self.assertEqual(set(record["targets"]), {"/a"})

    def test_without_a_binding_nothing_is_written(self):
        self.hold_lock()
        self.binding.unlink()
        self.assertIsNone(installed_payload.migrate_service(self.ghost))
        self.assertFalse(self.record.exists())

    def test_a_record_that_already_has_a_service_section_is_left_alone(self):
        self.hold_lock()
        installed_payload.update(self.ghost, {"service": _service(self.home)})
        written = self.record.read_bytes()
        self.assertIsNone(installed_payload.migrate_service(self.ghost))
        self.assertEqual(self.record.read_bytes(), written)

    def test_an_unavailable_receipt_is_reported_and_nothing_is_written(self):
        self.hold_lock()
        receipt = json.loads(self.receipt.read_text(encoding="utf-8"))
        binding = json.loads(self.binding.read_text(encoding="utf-8"))
        for change, reason in (
            ("missing", "receipt cannot be read"),
            ("unreadable", "cannot be read"),
            ("removed", "not an installed context-gateway-installation.v1 receipt"),
            ("other-schema", "not an installed context-gateway-installation.v1 receipt"),
            ("relative-path", "lacks absolute service file paths"),
        ):
            with self.subTest(change=change):
                if change == "missing":
                    self.receipt.unlink()
                elif change == "unreadable":
                    self.receipt.write_text("{broken", encoding="utf-8")
                elif change == "removed":
                    self.receipt.write_text(json.dumps(dict(receipt, status="removed")), encoding="utf-8")
                elif change == "other-schema":
                    self.receipt.write_text(json.dumps(dict(receipt, schema_version="v9")), encoding="utf-8")
                else:
                    self.receipt.write_text(json.dumps(dict(receipt, launch_agent="relative.plist")), encoding="utf-8")
                if change != "missing":
                    self.binding.write_text(json.dumps(dict(
                        binding, installation_digest="sha256:" + _hex(self.receipt.read_bytes()))), encoding="utf-8")
                with self.assertRaisesRegex(installed_payload.RecordError, reason):
                    installed_payload.migrate_service(self.ghost)
                self.assertFalse(self.record.exists())
        self.binding.write_text("[]", encoding="utf-8")
        with self.assertRaises(installed_payload.RecordError):
            installed_payload.migrate_service(self.ghost)

    def test_a_receipt_that_changed_after_its_binding_is_not_adopted(self):
        # The binding carries the digest of the receipt it committed; a receipt edited afterwards, even to a
        # valid-looking one, does not become the service section.
        self.hold_lock()
        receipt = json.loads(self.receipt.read_text(encoding="utf-8"))
        binding = json.loads(self.binding.read_text(encoding="utf-8"))
        for change in ("edited-receipt", "binding-digest", "binding-schema", "binding-extra-key"):
            with self.subTest(change=change):
                self.receipt.write_text(json.dumps(receipt), encoding="utf-8")
                self.binding.write_text(json.dumps(binding), encoding="utf-8")
                if change == "edited-receipt":
                    self.receipt.write_text(json.dumps(dict(receipt, launch_agent=str(self.home / "other.plist"))),
                                            encoding="utf-8")
                elif change == "binding-digest":
                    self.binding.write_text(json.dumps(dict(binding, installation_digest="sha256:" + "0" * 64)),
                                            encoding="utf-8")
                elif change == "binding-schema":
                    self.binding.write_text(json.dumps(dict(binding, schema_version="context-gateway-binding.v2")),
                                            encoding="utf-8")
                else:
                    self.binding.write_text(json.dumps(dict(binding, extra="x")), encoding="utf-8")
                with self.assertRaisesRegex(installed_payload.RecordError, "binding|receipt"):
                    installed_payload.migrate_service(self.ghost)
                self.assertFalse(self.record.exists())
        self.receipt.write_text(json.dumps(receipt), encoding="utf-8")
        self.binding.write_text(json.dumps(binding), encoding="utf-8")
        self.assertIsNotNone(installed_payload.migrate_service(self.ghost))

    def test_the_service_migration_writes_only_under_the_install_lock(self):
        with self.assertRaises(installed_payload.NotLockHolder):
            installed_payload.migrate_service(self.ghost)
        self.assertFalse(self.record.exists())


if __name__ == "__main__":
    unittest.main()

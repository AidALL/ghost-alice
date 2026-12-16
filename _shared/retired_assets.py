"""Delete discontinued Core assets and retain external edits for review.

Dependencies: Python 3.11+ standard library and existing installer classification
and merge-companion manifest helpers. Unknown ownership is preserved.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from datetime import datetime, timezone
import uuid

from installer_assets import (
    _content_hashes, classify_skill_root, path_entry_kind, remove_path,
    OWNERSHIP_GHOST_ALICE_MANAGED, OWNERSHIP_EXTERNALLY_MODIFIED_MANAGED,
)
from claude_commands import command_body_matches, skill_command_body
from install_destination import assert_mutation_path
from installer import locations
from install_transaction import _rename_path
import installed_payload
import atomic_write
import pending_manifest
import state_retention

RETIRED_SKILLS = ('harness-security-scan', 'session-intent-guard', 'jailbreak-detector')
RETIRED_COMMAND = 'jailbreak-detector.md'
COMMAND_TEMPLATE = skill_command_body('jailbreak-detector/SKILL.md')


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _pending(entry, root, platform):
    """Commit this operation's review once, including when it was already decided."""
    manifest = Path(root)/'pending-merges'/platform/'manifest.json'
    assert_mutation_path(manifest)
    def change(data):
        matches = [item for item in data['entries'] if item.get('id') == entry['id']]
        if matches:
            if len(matches) != 1 or any(matches[0].get(key) != entry[key] for key in
                    ('platform', 'source_path', 'backup_path', 'current_hash', 'change_kind')):
                raise ValueError(f'conflicting retirement review: {entry["id"]}')
            return False
        data['entries'].append(entry)
        return True
    return pending_manifest.update_manifest(manifest, _read_pending, change)


def _read_pending(path):
    try:
        data = pending_manifest.read_json(path)
    except FileNotFoundError:
        return {'version': 1, 'entries': []}
    if (not isinstance(data, dict) or not isinstance(data.get('entries'), list)
            or any(not isinstance(item, dict) for item in data['entries'])):
        raise ValueError(f'invalid retirement pending manifest: {path}')
    return data


def content_identity(path):
    """Hash every entry's bytes/type/link text, without exclusions or following links."""
    path = Path(path)
    rows = []
    def visit(entry, relative):
        mode = entry.lstat().st_mode
        if stat.S_ISLNK(mode):
            rows.append((relative, 'link', os.readlink(entry)))
        elif getattr(entry, 'is_junction', lambda: False)():
            raise ValueError(f'retirement junction needs review: {entry}')
        elif stat.S_ISDIR(mode):
            rows.append((relative, 'directory'))
            for child in sorted(entry.iterdir()):
                visit(child, f'{relative}/{child.name}')
        elif stat.S_ISREG(mode):
            rows.append((relative, 'file', hashlib.sha256(entry.read_bytes()).hexdigest()))
        else:
            raise ValueError(f'retirement special entry needs review: {entry}')
    visit(path, '.')
    return _digest(rows)


def _present(path: Path) -> bool:
    """Count a dangling link as present. Only a missing entry confirms absence."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _entry_identity(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def _core_skill_marker(marker: dict) -> bool:
    return (marker.get('owner') == 'ghost-alice' and not marker.get('addon_id')
            and marker.get('provided_kind') == 'skill')


def _recorded_link(backup: Path, root: Path, platform: str) -> bool:
    """A moved symlink has no ownership marker. Match the host's recorded link text."""
    target = str(backup.readlink())
    for suffix in ('', '.1'):
        log = root / 'install-state' / f'{platform}-events.jsonl{suffix}'
        if not log.is_file():
            continue
        with log.open(encoding='utf-8') as stream:
            for line in stream:
                if backup.parent.name not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(event, dict) and event.get('action') == 'retired-managed'
                        and event.get('phase') == 'moved' and 'work_path' not in event
                        and event.get('ownership') == OWNERSHIP_GHOST_ALICE_MANAGED
                        and event.get('backup_path') == str(backup) and event.get('link_target') == target):
                    return True
    return False


def legacy_retired_copy(group: Path, *, root: Path, platform: str, kind: str) -> Path | None:
    """Identify an unchanged Core entry in a retirement folder without work.json."""
    if re.fullmatch(r'[0-9a-f]{32}', group.name):
        entries = list(group.iterdir())
        if len(entries) != 1:
            return None
        backup = entries[0]
        name = backup.name
    elif kind == 'skill' and (match := re.fullmatch(r'(.+)-\d{8}T\d{6}Z?(?:-\d+)?', group.name)):
        backup, name = group, match[1]
    else:
        return None
    if kind == 'command':
        if (platform == 'claude' and name == RETIRED_COMMAND and path_entry_kind(backup) == 'non-directory'
                and backup.is_file() and command_body_matches(backup.read_text(encoding='utf-8'),
                                                              COMMAND_TEMPLATE, ignore_trailing_lf=True)):
            return backup
        return None
    if name not in RETIRED_SKILLS:
        return None
    if backup.is_symlink():
        return backup if _recorded_link(backup, root, platform) else None
    classified = classify_skill_root(backup, expected_asset_id=name, whole_copy=True)
    marker = classified.marker or {}
    if (classified.ownership == OWNERSHIP_GHOST_ALICE_MANAGED and marker.get('platform') == platform
            and _core_skill_marker(marker)):
        return backup
    return None


def _work_for(path, backup_root, platform, kind):
    root = Path(backup_root)
    root_kind = path_entry_kind(root)
    if root_kind == 'absent':
        return None
    if root_kind != 'directory':
        raise ValueError(f'invalid retirement backup root: {root}')
    matches = []
    for folder in sorted(root.iterdir()):
        work_path = folder/'work.json'
        if path_entry_kind(folder) != 'directory' or not _present(work_path):
            continue
        if work_path.is_symlink():
            raise ValueError(f'retirement work record is a link: {work_path}')
        work = json.loads(work_path.read_text(encoding='utf-8'))
        if not isinstance(work, dict):
            raise ValueError(f'invalid retirement work: {work_path}')
        if work.get('source_path') != str(path) or work.get('platform') != platform:
            continue
        if (work.get('schema_version') != 1 or work.get('id') != folder.name
                or re.fullmatch(r'[0-9a-f]{32}', folder.name) is None
                or work.get('backup_path') != str(folder/path.name)
                or work.get('provider') != 'core' or work.get('kind') != kind
                or work.get('phase') not in {'prepared', 'records-started', 'complete'}
                or work.get('ownership') not in {OWNERSHIP_GHOST_ALICE_MANAGED, OWNERSHIP_EXTERNALLY_MODIFIED_MANAGED}
                or not isinstance(work.get('content_identity'), str)
                or re.fullmatch(r'[0-9a-f]{64}', work['content_identity']) is None
                or not isinstance(work.get('entry_identity'), list) or len(work['entry_identity']) != 2
                or any(type(value) is not int for value in work['entry_identity'])
                or work.get('pending_id') != 'retired-'+folder.name):
            raise ValueError(f'invalid retirement work: {work_path}')
        matches.append((work_path, work))
    if len(matches) > 1:
        raise ValueError(f'multiple retirement operations for {path}')
    return matches[0] if matches else None


def _write_work(path, work):
    if path.is_symlink():
        raise ValueError(f'retirement work record is a link: {path}')
    atomic_write.write_json(path, work, sort_keys=True, sync_folder=True)


def _audit(event, result, phase, *, must_write=False):
    state_retention.append('install-state-events', event, json.dumps(dict(result, phase=phase, ts=datetime.now(timezone.utc).isoformat().replace('+00:00','Z')), sort_keys=True)+'\n', must_write=must_write)


def _restore_no_replace(source, destination):
    """Restore one owned entry atomically, or leave the backup for recovery."""
    # Guard entry parents, so a broken link remains an entry rather than an
    # attempted mutation of its target. Never check absence then rename.
    assert_mutation_path(source.parent)
    assert_mutation_path(destination.parent)
    if os.name == 'nt':
        # CPython os.rename uses MoveFileExW(flags=0), never REPLACE_EXISTING.
        # Keep the existing Windows retry behavior for transient move failures.
        _rename_path(source, destination)
        return
    try:
        if sys.platform == 'darwin':
            native = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True).renamex_np
            native.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            native.restype = ctypes.c_int
            ctypes.set_errno(0)
            # Darwin sys/stdio.h: RENAME_EXCL = 0x00000004.
            status = native(os.fsencode(source), os.fsencode(destination), 0x4)
            error = ctypes.get_errno()
        elif sys.platform.startswith('linux'):
            native = ctypes.CDLL(None, use_errno=True).renameat2
            native.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            native.restype = ctypes.c_int
            source_fd = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                destination_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    ctypes.set_errno(0)
                    # Linux uapi/linux/fs.h: RENAME_NOREPLACE = (1 << 0).
                    status = native(source_fd, os.fsencode(source.name), destination_fd, os.fsencode(destination.name), 1)
                    error = ctypes.get_errno()
                finally:
                    os.close(destination_fd)
            finally:
                os.close(source_fd)
        else:
            raise OSError(errno.ENOTSUP, 'atomic no-replace restore unavailable on this platform')
    except AttributeError as unavailable:
        raise OSError(errno.ENOTSUP, 'atomic no-replace restore symbol unavailable') from unavailable
    if status != 0:
        code = error or errno.EIO
        raise OSError(code, 'atomic no-replace restore failed: '+os.strerror(code), str(source), None, str(destination))


def _other_hosts(path, pending_root, platform):
    from uninstall_cleanup import platforms_referencing_target

    return platforms_referencing_target(path,
        current_manifest=Path(pending_root)/'install-state'/f'{platform}.json', current_platform=platform)


def _retire(path, *, ownership, backup_root, platform, pending_root, others, baseline=None,
            kind='skill', evidence=None):
    from uninstall_cleanup import release_target_records

    path = Path(path).absolute()
    pending_root = Path(pending_root)
    if others:
        release_target_records(root=pending_root, platform=platform, destination=path, kind=kind, provider='core')
        return dict(action='retired-incomplete', path=str(path), ownership=ownership,
                    reason='shared-retired-asset-still-discoverable', shared_platforms=others,
                    records_released=True)
    if ownership == OWNERSHIP_GHOST_ALICE_MANAGED:
        assert_mutation_path(path.parent if path.is_symlink() else path)
        remove_path(path)
        release_target_records(root=pending_root, platform=platform, destination=path, kind=kind, provider='core')
        return dict(action='retired-managed', path=str(path), ownership=ownership, platform=platform,
                    provider='core', kind=kind, records_released=True)

    identifier = uuid.uuid4().hex
    backup = Path(backup_root).absolute()/identifier/path.name
    work_path = backup.parent/'work.json'
    current_hash = hashlib.sha256(path.read_bytes()).hexdigest() if kind == 'command' else _digest(_content_hashes(path))
    work = dict(schema_version=1, id=identifier, phase='prepared', platform=platform, provider='core', kind=kind,
                source_path=str(path), backup_path=str(backup), ownership=ownership,
                evidence=evidence or {}, content_identity=content_identity(path), entry_identity=_entry_identity(path),
                current_hash=current_hash, snapshot_hash=_digest(baseline), pending_id='retired-'+identifier,
                created_at=datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'))
    _write_work(work_path, work)
    return _finish_retirement(work_path, work, pending_root)


def _finish_retirement(work_path, work, pending_root):
    """Finish a recorded move, including an interrupted upgrade."""
    from uninstall_cleanup import release_target_records

    path = Path(work['source_path'])
    platform, kind = work['platform'], work['kind']
    backup = Path(work['backup_path'])
    result = dict(action='retired-managed', path=str(path), backup_path=str(backup), work_path=str(work_path),
                  ownership=work['ownership'], platform=platform, provider='core', kind=kind,
                  content_identity=work['content_identity'])
    if 'link_target' in work:
        result.update(link_target=work['link_target'], current_hash=work['current_hash'])
    source_present, backup_present = _present(path), _present(backup)
    if source_present and backup_present:
        return dict(result, action='retired-incomplete', reason='retirement-path-collision')
    if not source_present and not backup_present:
        return dict(result, action='absent' if work['phase'] == 'complete' else 'retired-incomplete',
                    reason='retirement-copy-absent', records_released=work['phase'] == 'complete')
    observed = path if source_present else backup
    if _entry_identity(observed) != work['entry_identity']:
        return dict(result, action='retired-incomplete', reason='retirement-entry-changed')
    if content_identity(observed) != work['content_identity']:
        return dict(result, action='retired-incomplete', reason='retirement-content-changed')
    if source_present:
        if work['phase'] != 'prepared':
            return dict(result, action='retired-incomplete', reason='retirement-original-recreated')
        others = _other_hosts(path, pending_root, platform)
        if others:
            release_target_records(root=pending_root, platform=platform, destination=path, kind=kind, provider='core')
            return dict(result, action='retired-incomplete', reason='shared-retired-asset-still-discoverable',
                        shared_platforms=others, records_released=True)
        # Check entry parents: an owned link's source target is never mutated.
        assert_mutation_path(path.parent)
        assert_mutation_path(backup.parent)
        _rename_path(path, backup)
    if work['phase'] == 'complete':
        return dict(result, records_released=True)
    event = pending_root/'install-state'/f'{platform}-events.jsonl'
    review_committed = False
    try:
        if work['phase'] == 'prepared':
            _audit(event, result, 'moved', must_write=True)
            if work['ownership'] == OWNERSHIP_EXTERNALLY_MODIFIED_MANAGED:
                entry = dict(id=work['pending_id'], platform=platform,
                    skill=path.stem if kind == 'command' else path.name,
                    source_path=str(path), backup_path=str(backup), snapshot_hash=work['snapshot_hash'],
                    current_hash=work['current_hash'], change_kind='retired-managed',
                    reason='retired-managed-external-changes-preserved', ownership=work['ownership'],
                    decided=False, decision=None, created_at=work['created_at'])
                result['pending_entry_added'] = _pending(entry, pending_root, platform)
                review_committed = True
            work['phase'] = 'records-started'
            _write_work(work_path, work)
        release_target_records(root=pending_root, platform=platform, destination=path, kind=kind, provider='core')
        work['phase'] = 'complete'
        _write_work(work_path, work)
        return dict(result, records_released=True)
    except Exception as original:
        original.add_note(f'retirement paths: source={path}; backup={backup}; work={work_path}')
        # A review may have committed just before its writer reported failure.
        # Unreadable review state also keeps the backup; it cannot prove restoration safe.
        if work['phase'] != 'prepared' or review_committed:
            raise
        try:
            entries = _read_pending(pending_root/'pending-merges'/platform/'manifest.json')['entries']
            if any(entry.get('id') == work['pending_id'] for entry in entries):
                raise original
        except (OSError, ValueError):
            raise original
        try:
            _restore_no_replace(backup, path)
        except Exception as rollback:
            failure = dict(result, rollback_error=str(rollback),
                           rollback_status='collision' if isinstance(rollback, FileExistsError) else 'failed')
            _audit(event, failure, 'rollback-failed')
            raise RuntimeError(f'retirement failed for active entry {path}; recovery backup remains at {backup}; rollback failed: {rollback}') from original
        _audit(event, result, 'rolled-back')
        raise


def _inventory_target(path, pending_root, platform):
    state_path = Path(pending_root)/'install-state'/f'{platform}.json'
    state = installed_payload.read_inventory(state_path, platform=platform)
    if state is None:
        return None
    matches = [row for row in state['targets']
               if installed_payload.inventory_destination(row['dest_path']).absolute() == path]
    if len(matches) > 1:
        raise ValueError(f'ambiguous retired asset inventory: {path}')
    return matches[0] if matches else None


def _release_missing_records(path, pending_root, platform, kind, recorded=None):
    """Release only a confirmed Core reference after the entry has gone."""
    from uninstall_cleanup import release_target_records

    targets = (installed_payload.read(pending_root) or {}).get('targets', {})
    key = installed_payload.target_key(path, targets)
    if key in targets:
        entry = targets[key]
        if (not isinstance(entry, dict) or entry.get('kind') != kind or
                entry.get('provider') != 'core' or entry.get('name') != path.name or
                platform not in installed_payload.target_hosts(key, entry)):
            return False
    elif not recorded:
        return False
    release_target_records(root=pending_root, platform=platform, destination=path, kind=kind, provider='core')
    return True


def retire_skill(path, *, platform, source_root, pending_root):
    path = Path(path).absolute()
    if path.name not in RETIRED_SKILLS:
        raise ValueError('asset is not a retired Core skill')
    backup_root = Path(pending_root)/'deprecated-skill-backups'
    if previous := _work_for(path, backup_root, platform, 'skill'):
        return _finish_retirement(*previous, Path(pending_root))
    present = _present(path)
    recorded = _inventory_target(path, pending_root, platform)
    if recorded and (recorded['target_name'] != path.name or recorded.get('owner') == 'addon' or recorded.get('addon_id')):
        return dict(action='preserved' if present else 'absent', path=str(path), reason='different-inventory-target')
    if not present:
        released = _release_missing_records(path, pending_root, platform, 'skill', recorded)
        return dict(action='absent', path=str(path), records_released=released)
    others = _other_hosts(path, pending_root, platform)
    if path.is_symlink():
        target = path.resolve(strict=False)
        expected = (Path(source_root)/path.name).resolve(strict=False)
        recorded_source = recorded.get('source_path') if recorded else None
        if target == expected or (isinstance(recorded_source, str) and recorded_source
                                 and target == Path(recorded_source).resolve(strict=False)):
            return _retire(path, ownership=OWNERSHIP_GHOST_ALICE_MANAGED, others=others,
                           backup_root=backup_root, platform=platform, pending_root=pending_root)
        return dict(action='preserved', path=str(path), reason='unproven-retired-link')
    classification = classify_skill_root(path, expected_asset_id=path.name, repo_root=Path(source_root), whole_copy=True)
    if classification.ownership not in {OWNERSHIP_GHOST_ALICE_MANAGED, OWNERSHIP_EXTERNALLY_MODIFIED_MANAGED}:
        return dict(action='preserved', path=str(path), ownership=classification.ownership, reason=classification.reason)
    marker = classification.marker or {}
    if not _core_skill_marker(marker):
        return dict(action='preserved', path=str(path), reason='unproven-retired-core-marker')
    previous_source = marker.get('source_repo')
    recorded_source = recorded.get('source_path') if recorded else None
    if not isinstance(previous_source, str) or not previous_source:
        return dict(action='preserved', path=str(path), reason='unproven-retired-source')
    if (Path(previous_source).resolve() != Path(source_root).resolve()
            and (not isinstance(recorded_source, str) or not recorded_source
                 or Path(recorded_source).resolve() != (Path(previous_source)/path.name).resolve())):
        return dict(action='preserved', path=str(path), reason='unproven-retired-source')
    if marker.get('platform') != platform and recorded is None:
        return dict(action='preserved', path=str(path), reason='unproven-retired-platform')
    evidence = dict(classification_reason=classification.reason, source_repo=previous_source,
                    source_commit=marker.get('source_commit'), install_target=recorded)
    return _retire(path, ownership=classification.ownership, others=others,
        backup_root=backup_root, platform=platform,
        pending_root=pending_root, baseline=marker, evidence=evidence)


def retire_command(path, *, source_root, pending_root=None):
    path = Path(path).absolute()
    pending_root = Path(pending_root) if pending_root is not None else locations.record_root()
    backup_root = path.parent.parent/'retired-command-backups'
    if path.name != RETIRED_COMMAND:
        return {'action':'preserved', 'path':str(path)}
    if previous := _work_for(path, backup_root, 'claude', 'command'):
        return _finish_retirement(*previous, pending_root)
    if not _present(path):
        released = _release_missing_records(path, pending_root, 'claude', 'command')
        return dict(action='absent', path=str(path), records_released=released)
    others = _other_hosts(path, pending_root, 'claude')
    if path_entry_kind(path) != 'non-directory' or not path.is_file():
        return {'action':'preserved', 'path':str(path), 'reason':'unknown-command-ownership'}
    content = path.read_text(encoding='utf-8')
    if not content.startswith('@jailbreak-detector/SKILL.md\n') or '$ARGUMENTS' not in content:
        return {'action':'preserved', 'path':str(path), 'reason':'unknown-command-ownership'}
    unchanged = command_body_matches(content, COMMAND_TEMPLATE, ignore_trailing_lf=True)
    ownership = OWNERSHIP_GHOST_ALICE_MANAGED if unchanged else OWNERSHIP_EXTERNALLY_MODIFIED_MANAGED
    return _retire(path, ownership=ownership, backup_root=backup_root, others=others,
        platform='claude', pending_root=pending_root, baseline=COMMAND_TEMPLATE, kind='command',
        evidence=dict(classification_reason='retired-command-template'))


def retire_obsolete_skills_and_command(
    *, skills_root: Path, source_root: Path, ghost_root: Path, platform: str,
    commands_root: Path | None, write_detail: Callable[[str], None],
) -> list[dict]:
    """Write one JSON result per target and return the unfinished results."""
    tasks = [
        (retire_skill, skills_root / name,
         dict(platform=platform, source_root=source_root, pending_root=ghost_root))
        for name in RETIRED_SKILLS
    ]
    if platform == 'claude' and commands_root is not None:
        tasks.append((retire_command, commands_root / RETIRED_COMMAND,
                      dict(source_root=source_root, pending_root=ghost_root)))

    unfinished = []
    for operation, path, kwargs in tasks:
        try:
            result = operation(path, **kwargs)
        except (OSError, ValueError, RuntimeError) as error:
            try:
                source_exists = _present(path)
            except OSError:
                source_exists = None
            result = dict(action='retired-incomplete', path=str(path),
                          reason='retirement-failed', source_exists=source_exists,
                          errors=[str(error), *getattr(error, '__notes__', [])])
        result['platform'] = platform
        write_detail(json.dumps(result, sort_keys=True))
        if result['action'] == 'retired-incomplete':
            unfinished.append(result)
    return unfinished


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--skills-root', type=Path, required=True)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--ghost-root', type=Path, required=True)
    parser.add_argument('--platform', choices=('codex','claude'), required=True)
    parser.add_argument('--commands-root', type=Path)
    args = parser.parse_args(argv)
    unfinished = retire_obsolete_skills_and_command(
        skills_root=args.skills_root, source_root=args.source_root,
        ghost_root=args.ghost_root, platform=args.platform,
        commands_root=args.commands_root, write_detail=print,
    )
    return 1 if unfinished else 0


if __name__ == '__main__':
    raise SystemExit(main())

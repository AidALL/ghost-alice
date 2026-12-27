"""Read eligible Aside tasks in one project or across an explicitly selected profile."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import time

_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def _is_real_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    return not bool(getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR)


def _bootstrap_shared() -> Path:
    """Register the verified package-local `_shared` directory without consulting CWD or PYTHONPATH (F-02, PX-02)."""
    script_dir = Path(__file__).resolve().parent
    candidates = (
        script_dir.parent / "skills" / "_shared",
        script_dir.parent.parent / "_shared",
    )
    for candidate in candidates:
        if _is_real_dir(candidate) and (candidate / "binding_validation.py").is_file():
            resolved = candidate.resolve()
            shared_str = str(resolved)
            if shared_str not in sys.path:
                sys.path.insert(0, shared_str)
            return resolved
    raise FileNotFoundError(f"Verified package-local _shared directory not found relative to {script_dir}")


_bootstrap_shared()

import binding_validation  # noqa: E402
import install_destination  # noqa: E402
import ledger_access  # noqa: E402
import source_reference  # noqa: E402

_INVALID_TEXT = object()
_VIRTUAL_HOME_SUFFIX = (".aside", "runtime", "home")


def _sqlite_text(raw):
    # sqlite3 otherwise aborts iteration and includes part of the message in its exception.
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return _INVALID_TEXT


def _unique_object(pairs):
    try:
        return binding_validation.unique_json_object(pairs)
    except ValueError as exc:
        raise ValueError('Ambiguous Aside JSON object') from exc


def _decode(raw):
    """Reject ambiguous fields and isolate malformed JSON to its source row."""
    try:
        return json.loads(raw, object_pairs_hook=_unique_object)
    except (TypeError, ValueError, RecursionError):
        return None


def _is_aside_virtual_home(path: Path) -> bool:
    lower_parts = tuple(part.lower() for part in path.parts)
    width = len(_VIRTUAL_HOME_SUFFIX)
    return len(lower_parts) >= width and lower_parts[-width:] == _VIRTUAL_HOME_SUFFIX


def _has_aside_virtual_home_segment(path: Path) -> bool:
    lower_parts = tuple(part.lower() for part in path.parts)
    width = len(_VIRTUAL_HOME_SUFFIX)
    for index in range(len(lower_parts) - width + 1):
        if lower_parts[index:index + width] == _VIRTUAL_HOME_SUFFIX:
            return True
    return False


def _resolve_home(env=None, *, script_file: str | Path = __file__) -> tuple[Path, bool]:
    """Validate user home, performing verified ownership-checked rebase for `.aside/runtime/home` (AS-1)."""
    candidate = install_destination.home_directory(env)
    if not candidate.is_absolute():
        raise ValueError('User home directory must be an absolute path')
    if candidate.is_symlink():
        raise ValueError('Redirected or symlinked user home directory is not trusted')
    if _is_aside_virtual_home(candidate):
        # Verify the virtual home chain has no symlinks and rebase to the owning account home only when
        # this script is the installed Aside reader inside that same account (AS-1).
        for ancestor in (candidate, candidate.parent, candidate.parents[1], candidate.parents[2]):
            if os.path.lexists(ancestor) and ancestor.is_symlink():
                raise ValueError('Redirected or symlinked Aside virtual runtime home is not trusted')
        real_home = candidate.parents[2]
        if not real_home.is_dir():
            raise ValueError('Owning account home for Aside virtual runtime home does not exist')
        resolved_real = real_home.resolve()
        if _has_aside_virtual_home_segment(resolved_real):
            raise ValueError('Nested Aside virtual runtime home cannot be used as user home')
        if hasattr(os, 'geteuid') and resolved_real.stat().st_uid != os.geteuid():
            raise ValueError('Account home for Aside virtual runtime home is not owned by the current user')
        expected_script = resolved_real / '.ghost-alice' / 'adapters' / 'bin' / 'aside_sync.py'
        actual_script = Path(script_file).resolve()
        if not expected_script.is_file() or expected_script.resolve() != actual_script:
            raise ValueError(
                'Aside virtual runtime home (.aside/runtime/home) rebase requires the installed account reader'
            )
        return resolved_real, True
    if _has_aside_virtual_home_segment(candidate):
        raise ValueError('Aside virtual runtime home (.aside/runtime/home) cannot be used as user home')
    resolved = candidate.resolve()
    if _has_aside_virtual_home_segment(resolved):
        raise ValueError('Aside virtual runtime home (.aside/runtime/home) cannot be used as user home')
    if hasattr(os, 'geteuid') and resolved.exists():
        if resolved.stat().st_uid != os.geteuid():
            raise ValueError('User home directory is not owned by the current user')
    return resolved, False


def _validated_home(env=None) -> Path:
    home, _ = _resolve_home(env)
    return home


def _managed_install_roots(home: Path, *, script_file: str | Path = __file__) -> tuple[Path | None, Path | None]:
    """Return `(install_home, install_ghost_root)` when running as the installed managed reader (AS-3)."""
    try:
        actual_script = Path(script_file).resolve()
    except OSError:
        return None, None
    expected_ghost = (home / '.ghost-alice').resolve()
    expected_script = expected_ghost / 'adapters' / 'bin' / 'aside_sync.py'
    if expected_script.is_file() and expected_script.resolve() == actual_script:
        return home.resolve(), expected_ghost
    parts = actual_script.parts
    if len(parts) >= 5 and parts[-4:] == ('.ghost-alice', 'adapters', 'bin', 'aside_sync.py'):
        return actual_script.parents[3], actual_script.parents[2]
    return None, None


def _check_write_bindings(home: Path, root: Path, *, env=None, script_file: str | Path = __file__) -> None:
    """Validate environment bindings and ledger migration barrier before any write (AS-3, R6-01)."""
    source_env = os.environ if env is None else env
    install_home, expected_ghost = _managed_install_roots(home, script_file=script_file)
    expected_ledger = ledger_access.managed_adapter_root(expected_ghost, 'aside')
    if expected_ledger is not None and Path(root).resolve() != expected_ledger:
        raise ValueError('Binding conflict with registered Aside ledger root')
    conflicts = binding_validation.validate_binding_conflicts(
        source_env,
        expected_home=install_home or home,
        expected_ghost_root=expected_ghost,
        expected_ledger_root=expected_ledger,
        expected_platform='aside',
    )
    if conflicts:
        raise ValueError('Binding conflict prevents Aside ledger write: ' + '; '.join(conflicts))
    ledger_access.require_writable_root(root, env=source_env)


def _user_task_source(sid, raw, *, allow_new_tab: bool = False) -> str | None:
    trigger = _decode(raw)
    if not (isinstance(trigger, dict) and trigger.get('type') == 'user' and isinstance(sid, str) and sid):
        return None
    source = trigger.get('source')
    if source == 'tasks-page':
        return 'tasks-page'
    if allow_new_tab and source == 'new-tab':
        return 'new-tab'
    return None


def _user_task(sid, raw, *, allow_new_tab: bool = False) -> bool:
    return _user_task_source(sid, raw, allow_new_tab=allow_new_tab) is not None


def _project_sessions(db, project, *, after=None, session=None, allow_new_tab: bool = False):
    """Match both project ownership and the session's own working directory."""
    rows = db.execute("""SELECT s.id,s.trigger,s.cwd,p.workspace_path FROM sessions s
        JOIN projects p ON s.project_id=p.id WHERE s.parent_id IS NULL AND s.branched_from IS NULL
        AND s.detached_from_project=0 AND s.incognito=0 AND s.ephemeral=0
        AND (:after IS NULL OR s.rowid > :after) AND (:session IS NULL OR s.id=:session)
        AND p.workspace_path COLLATE NOCASE IN (:path,:posix) AND s.cwd COLLATE NOCASE IN (:path,:posix)""",
        dict(after=after, session=session, path=str(project), posix=project.as_posix()))
    for sid, raw, cwd, workspace in rows:
        if not all(isinstance(value, str) and Path(value) == project for value in (cwd, workspace)):
            continue
        source = _user_task_source(sid, raw, allow_new_tab=allow_new_tab)
        if source is not None:
            yield sid, source


def _valid_text(value):
    # Python's JSON decoder accepts lone surrogates that SQLite cannot store as UTF-8.
    return isinstance(value, str) and bool(value.strip()) and not binding_validation.has_lone_surrogate(value)


def _input(row, *, trigger_source: str = 'tasks-page'):
    if _INVALID_TEXT in row:
        return None
    turn, raw_input, _, _, aborted, resumes, steering = row
    if aborted is not None or resumes != 0 or _decode(steering) != []:
        return None
    inputs = _decode(raw_input)
    if not isinstance(inputs, list) or not all(isinstance(item, dict)
            and item.get('role') in ('system-message', 'user') for item in inputs):
        return None
    users = [item for item in inputs if item['role'] == 'user']
    if len(users) != 1 or users[0].get('truncated'):
        return None
    prompt = users[0].get('content')
    if _valid_text(turn) and _valid_text(prompt):
        return dict(turn_id=turn, trigger=trigger_source, prompt=prompt)


def _completed(row, *, trigger_source: str = 'tasks-page'):
    finished = row[3]
    if type(finished) is not int or finished <= 0:
        return None
    incoming = _input(row, trigger_source=trigger_source)
    finals = _decode(row[2])
    if not incoming or not isinstance(finals, list) or len(finals) != 1 or not isinstance(finals[0], dict):
        return None
    final = finals[0]
    parts, response = final.get('content'), final.get('responseId')
    if (final.get('role') != 'assistant' or final.get('stopReason') != 'stop' or final.get('truncated')
            or not isinstance(parts, list) or not all(isinstance(p, dict) and p.get('type') == 'text'
                and isinstance(p.get('text'), str) and not p.get('truncated') for p in parts)):
        return None
    text = ''.join(p['text'] for p in parts)
    if _valid_text(response) and _valid_text(text):
        return dict(incoming, response_id=response, text=text)


_TURNS = """SELECT turn_id,user_message,final_assistant_message,finished_at,
    aborted_at,resume_attempts,steering_messages FROM session_turns WHERE session_id=?"""


_REQUIRED = {
    'projects': 'id workspace_path',
    'sessions': 'id project_id cwd trigger parent_id branched_from detached_from_project incognito ephemeral created_at',
    'session_turns': ('id session_id turn_id user_message final_assistant_message finished_at aborted_at '
                      'resume_attempts steering_messages'),
}


def _check_profile(db):
    """Use the fields the reader consumes, independent of the application version."""
    columns = {table: {row[1] for row in db.execute(f'PRAGMA table_info({table})')} for table in _REQUIRED}
    missing = [f'{table}.{name}' for table, names in _REQUIRED.items()
               for name in names.split() if name not in columns[table]]
    if missing:
        raise ValueError('Incompatible Aside schema. Missing ' + ', '.join(missing))
    return columns['sessions']


def _staged_turns(root: Path, profile: str) -> dict[str, dict[str, dict[str, str]]]:
    """Only explicit receipts stand alone. Automatic inputs require their active profile consent."""
    db_path = Path(root).expanduser().resolve() / 'ghost-state.sqlite3'
    if not db_path.is_file():
        return {}
    staged: dict[tuple[str, str], dict[str, str]] = {}
    finalized_turns: set[tuple[str, str]] = set()
    finalized_inputs: set[tuple[str, str]] = set()
    prefix = 'host-profile:'
    try:
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=0.5)) as ldb:
            ldb.execute('PRAGMA query_only=ON')
            tables = {row[0] for row in ldb.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'intent_events' not in tables:
                return {}
            # Legacy tasks-page inputs shared a recording path with automatic staging.
            # An explicit exchange or reissued receipt proves consent for exactly one input.
            receipts = set(ldb.execute(
                """SELECT session_id, json_extract(event_json, '$.input_event_id') FROM intent_events
                   WHERE platform='aside' AND (
                       (json_extract(event_json, '$.recording_path')='aside-exchange'
                        AND json_extract(event_json, '$.event')='intent-updated')
                       OR (json_extract(event_json, '$.recording_path')='aside-receipt'
                           AND json_extract(event_json, '$.event')='receipt-issued'))"""
            ))
            for sid, input_event_id, link_key, path in ldb.execute(
                """SELECT session_id,
                          json_extract(event_json, '$.input_event_id'),
                          json_extract(event_json, '$.link_key'),
                          json_extract(event_json, '$.recording_path')
                   FROM intent_events
                   WHERE platform='aside'
                     AND json_extract(event_json, '$.event')='input-observed'
                     AND json_extract(event_json, '$.link_key') LIKE 'host-profile:%'"""
            ):
                if (not isinstance(sid, str) or not sid
                        or not isinstance(input_event_id, str) or not input_event_id
                        or not isinstance(link_key, str) or not link_key.startswith(prefix)):
                    continue
                parsed = _decode(link_key[len(prefix):])
                if (isinstance(parsed, list) and len(parsed) == 3
                        and parsed[0] == profile
                        and isinstance(parsed[1], str) and parsed[1]
                        and (parsed[2] == 'new-tab' and path == 'host-turn'
                             or parsed[2] == 'tasks-page' and (
                                 path == 'aside-receipt' or (sid, input_event_id) in receipts))):
                    staged[(sid, parsed[1])] = {
                        'trigger': parsed[2],
                        'input_event_id': input_event_id,
                        'link_key': link_key,
                    }
            if staged and 'core_reply_origins' in tables:
                for sid, observed_input_id, turn_id, src_profile, orig_link_key in ldb.execute(
                    """SELECT session_id,
                              json_extract(origin_json, '$.observed_input_id'),
                              json_extract(origin_json, '$.turn_id'),
                              json_extract(origin_json, '$.source_profile'),
                              json_extract(origin_json, '$.link_key')
                       FROM core_reply_origins
                       WHERE platform='aside'"""
                ):
                    if not isinstance(sid, str) or not sid:
                        continue
                    if isinstance(observed_input_id, str) and observed_input_id:
                        finalized_inputs.add((sid, observed_input_id))
                    if isinstance(turn_id, str) and turn_id and src_profile == profile:
                        finalized_turns.add((sid, turn_id))
                    if isinstance(orig_link_key, str) and orig_link_key.startswith(prefix):
                        parsed_origin = _decode(orig_link_key[len(prefix):])
                        if (isinstance(parsed_origin, list) and len(parsed_origin) == 3
                                and parsed_origin[0] == profile
                                and isinstance(parsed_origin[1], str) and parsed_origin[1]):
                            finalized_turns.add((sid, parsed_origin[1]))
    except (OSError, sqlite3.Error):
        return {}
    result: dict[str, dict[str, dict[str, str]]] = {}
    for (sid, turn_id), info in staged.items():
        if (sid, turn_id) in finalized_turns or (sid, info['input_event_id']) in finalized_inputs:
            continue
        result.setdefault(sid, {})[turn_id] = info
    return result


def _consented_tasks_page_sessions(root: Path, profile: str, watch_scope: str | None = None) -> set[str]:
    """Resume only tasks observed under this installation lifetime, excluding unscoped history."""
    if not watch_scope:
        return set()
    path = Path(root).expanduser().resolve() / 'ghost-state.sqlite3'
    if not path.is_file():
        return set()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='intent_events'").fetchone():
            return set()
        entries = db.execute("""SELECT session_id, json_extract(event_json,'$.link_key') FROM intent_events
            WHERE platform='aside' AND json_extract(event_json,'$.event')='input-observed'
            AND json_extract(event_json,'$.recording_path')='profile-watch'
            AND json_extract(event_json,'$.watch_scope')=?""", (watch_scope,))
        consented = set()
        for sid, key in entries:
            if isinstance(key, str) and key.startswith('host-profile:'):
                parts = _decode(key.removeprefix('host-profile:'))
                if isinstance(parts, list) and len(parts) == 3 and parts[0] == profile and parts[2] == 'tasks-page':
                    consented.add(sid)
        return consented


def _staged_new_tab_session_ids(staged_turns: dict[str, dict[str, dict[str, str]]]) -> set[str]:
    return {
        sid
        for sid, turns in staged_turns.items()
        if any(info.get('trigger') == 'new-tab' for info in turns.values())
    }


def _staged_pairs(rows, staged_for_session, trigger='new-tab'):
    """Complete only the turns identified by open receipts for this same native trigger."""
    pairs: list[dict | None] = []
    for row in rows:
        turn_id = row[0]
        if not isinstance(turn_id, str):
            continue
        info = staged_for_session.get(turn_id)
        if not info or info.get('trigger') != trigger:
            continue
        completed = _completed(row, trigger_source=trigger)
        if completed is not None:
            completed['reply_only'] = True
            completed['link_key'] = info['link_key']
            completed['input_event_id'] = info['input_event_id']
        pairs.append(completed)
    return pairs


def _profile_sessions(
    db,
    *,
    session=None,
    since=None,
    staged_sessions=frozenset(),
    consented_sessions=frozenset(),
    allow_new_tab: bool = False,
):
    """A missing project must be explicit. A broken reference never becomes a standalone task."""
    columns = _check_profile(db)
    filters = ''.join(f' AND s.{key} IS NULL' for key in ('routine_id', 'channel_route_key') if key in columns)
    params = dict(session=session, since=since)
    since_clause = "(:since IS NULL OR (typeof(s.created_at)='integer' AND s.created_at BETWEEN :since AND unixepoch()))"
    existing_eligible = set(staged_sessions) | set(consented_sessions)
    if existing_eligible and since is not None:
        staged_placeholders = []
        for idx, eligible_id in enumerate(sorted(existing_eligible)):
            key = f'eligible_{idx}'
            params[key] = eligible_id
            staged_placeholders.append(f':{key}')
        since_clause = f"({since_clause[:-1]} OR s.id IN ({','.join(staged_placeholders)})))"
    rows = db.execute("""SELECT s.id,s.trigger,s.cwd,s.project_id,p.workspace_path FROM sessions s
        LEFT JOIN projects p ON s.project_id=p.id
        WHERE s.parent_id IS NULL AND s.branched_from IS NULL
        AND s.detached_from_project=0 AND s.incognito=0 AND s.ephemeral=0
        AND (:session IS NULL OR s.id=:session)
        AND """ + since_clause + """
        AND (SELECT count(*) FROM sessions WHERE id=s.id)=1
        AND (s.project_id IS NULL OR (SELECT count(*) FROM projects WHERE id=s.project_id)=1)""" + filters,
        params)
    for sid, raw, cwd, pid, workspace in rows:
        if not _valid_text(cwd) or not Path(cwd).is_absolute():
            continue
        source = _user_task_source(sid, raw, allow_new_tab=(allow_new_tab or sid in staged_sessions))
        if source is None:
            continue
        if pid is None or (_valid_text(pid) and _valid_text(workspace) and Path(cwd) == Path(workspace)):
            yield sid, source


def _pending(db, session, *, trigger_source: str = 'tasks-page'):
    # A malformed second open row also rules out issuing a receipt. Never pick the last row.
    rows = db.execute(_TURNS + ' AND finished_at IS NULL AND aborted_at IS NULL LIMIT 2', (session,)).fetchall()
    if len(rows) != 1 or (rows[0][2] is not None and _decode(rows[0][2]) != []):
        return None
    incoming = _input(rows[0], trigger_source=trigger_source)
    if incoming and db.execute('SELECT count(*) FROM session_turns WHERE session_id=? AND turn_id=?',
                               (session, incoming['turn_id'])).fetchone()[0] == 1:
        return incoming


def _reader(database, *, profile=False):
    if database.resolve(strict=True) != database:
        raise ValueError('Unexpected Aside database location')
    uri = database.as_uri() + '?mode=ro'
    if profile:
        # A normal read-only open of a stopped WAL database would create the two sidecars.
        # Only use a short immutable snapshot for a WAL header with no outstanding WAL.
        # Keep SQLite locking for rollback journals and read live schema changes from WAL.
        if not Path(str(database) + '-wal').exists():
            with database.open('rb') as stream:
                if stream.read(20)[18:20] == b'\x02\x02':
                    uri += '&immutable=1'
        elif not Path(str(database) + '-shm').exists():
            raise ValueError('Aside WAL is missing its shared memory file. Open Aside and retry.')
    db = sqlite3.connect(uri, uri=True, timeout=0.2 if profile else 5.0)
    db.text_factory = _sqlite_text
    db.execute('PRAGMA query_only=ON')
    return db


def sync(database, project, session, core, root, *, receipt=False, watch=False, home=None):
    """Close the host read snapshot before opening the ledger write transaction."""
    staged_turns = _staged_turns(root, database.parent.name) if session is not None else {}
    staged_new_tab = _staged_new_tab_session_ids(staged_turns)
    allow_new_tab = bool(receipt or (session is not None and session in staged_new_tab))
    with closing(_reader(database, profile=project is None)) as db:
        db.execute('BEGIN')
        entries = sorted(
            _profile_sessions(db, session=session, staged_sessions=staged_new_tab, allow_new_tab=allow_new_tab)
            if project is None
            else _project_sessions(db, project, session=session, allow_new_tab=allow_new_tab)
        )
        ids = [sid for sid, _ in entries]
        if session is None:
            return ids
        if ids != [session]:
            raise ValueError('No unique supported task in this ' + ('profile' if project is None else 'project'))
        trigger_source = entries[0][1]
        if receipt:
            pending = _pending(db, session, trigger_source=trigger_source)
            if not pending:
                raise ValueError('No unique supported open turn in this task')
            pairs = []
        elif trigger_source == 'new-tab':
            # F-05 / B-01: single-turn new-tab consent never expands to unstaged past or open turns.
            pending = None
            rows = db.execute(_TURNS + ' ORDER BY id', (session,)).fetchall()
            pairs = _staged_pairs(rows, staged_turns.get(session, {}))
        else:
            pending = _pending(db, session, trigger_source=trigger_source) if watch else None
            pairs = [
                _completed(row, trigger_source=trigger_source)
                for row in db.execute(_TURNS + ' ORDER BY id', (session,))
            ]
    return _record(database, session, core, root, pairs, pending, receipt=receipt, home=home)


def _record(database, session, core, root, pairs, pending, *, receipt=False, home=None, profile_watch=False,
            watch_scope=None):
    recorded = 0
    skipped = pairs.count(None)
    if pending or len(pairs) > skipped:
        resolved_home = _validated_home() if home is None else home
        _check_write_bindings(resolved_home, root)
        with core.storage_transaction(root) as transaction:
            # Re-verify writable root inside the nested storage transaction (AS-3, R6-01).
            ledger_access.require_writable_root(root)
            owner = dict(root=root, platform='aside', session_id=session,
                         source_profile=database.parent.name, transaction=transaction)
            for pair in pairs:
                if not pair:
                    continue
                if pair.get('reply_only'):
                    # Core rechecks the staged ID, native key and prompt in this same transaction.
                    recorded += int(bool(core.record_host_reply(
                        root=root,
                        platform='aside',
                        session_id=session,
                        transaction=transaction,
                        link_key=pair['link_key'],
                        input_event_id=pair['input_event_id'],
                        source_profile=database.parent.name,
                        trigger=pair['trigger'],
                        prompt=pair['prompt'],
                        turn_id=pair['turn_id'],
                        response_id=pair['response_id'],
                        text=pair['text'],
                    )))
                else:
                    recorded += core.record_host_turn(**owner, **pair, profile_watch=profile_watch,
                                                      watch_scope=watch_scope)
            if pending:
                staged = core.record_host_input(**owner, **pending, explicit_receipt=receipt, profile_watch=profile_watch,
                                                watch_scope=watch_scope)
                if receipt:
                    return staged
    result = dict(session_id=session, recorded=recorded, unchanged=len(pairs) - skipped - recorded, skipped=skipped)
    if pending:
        result.update(input_event_id=staged['input_event_id'], skipped=skipped - 1)
    return result


def _print(result):
    print(json.dumps(result), flush=True)


def _register(core, owner, receipt, choice, *, home=None):
    """One explicitly selected execution unit. No file references or command strings."""
    fields = {'input_event_id', 'current_goal', 'work_unit_id', 'criterion', 'boundary_ref', 'reason'}
    if (not isinstance(choice, dict) or set(choice) != fields or choice['input_event_id'] != receipt['input_event_id']
            or not all(_valid_text(v) and len(v) <= 1024 for v in choice.values())):
        return None
    resolved_home = _validated_home() if home is None else home
    _check_write_bindings(resolved_home, owner['root'])
    unit = dict(work_unit_id=choice['work_unit_id'], contract_revision=1)
    delta = dict(current_goal=choice['current_goal'], acceptance_criteria=[
        dict(unit, id='AC1', source='user-said', summary=choice['criterion'])])
    candidate = dict(schema_version='response-route.v2',
        routing_surface=dict(response_mode='normal', boundary_contract='required', reason=choice['reason']),
        declared_remaining_work=dict(schema_version='declared-remaining-work.v1', control='active', items=[]),
        work_units=[dict(unit, kind='execution', selectable=True,
                         owner=dict(platform='aside', session_id=owner['session_id']))],
        selected_work_unit_ids=[unit['work_unit_id']], selected_criteria=[dict(unit, criterion_id='AC1')])
    event = receipt['input_event_id']
    with core.storage_transaction(owner['root']) as db:
        ledger_access.require_writable_root(owner['root'])
        before = core.read_session_state(**owner, transaction=db)
        if (before['latest_input_event_id'] != event or before.get('answered_input_event_id') == event
                or before['ledger_revision'] != receipt['ledger_revision']):
            return None
        core.record_turn(**owner, expected_input_event_id=event, transaction=db, recording_path='aside-exchange',
                         expected_revision=before['ledger_revision'], intent_delta=delta)
        updated = core.read_session_state(**owner, transaction=db)
        route = core.record_response_route(**owner, expected_input_event_id=event, transaction=db,
            expected_revision=updated['ledger_revision'], candidate=candidate, boundary_ref=choice['boundary_ref'])
        if route['status'] != 'ready':
            raise ValueError('Unconfirmed selection')
        return dict(status='ready', input_event_id=event, registration_sequence=route['registration_sequence'])


def _publish(folder, name, payload):
    """Expose a complete exchange document exactly once, even with competing writers."""
    if folder.resolve(strict=True) != folder:
        raise ValueError('Unexpected exchange path')
    target = folder / name
    output = tempfile.NamedTemporaryFile(mode='w', encoding='utf8', dir=folder, delete=False)
    staged = Path(output.name)
    try:
        with output:
            json.dump(payload, output)
        # Windows rename refuses an existing destination. On Unix only the
        # link operation preserves the exclusive creation guarantee here.
        if os.name == 'nt':
            staged.rename(target)
        else:
            os.link(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def exchange_one(database, project, session, core, root, seconds, *, home=None):
    """Exchange JSON with one selected task when the model only has project file tools."""
    owner = dict(root=root, platform='aside', session_id=session)
    if session not in sync(database, project, None, core, root, home=home):
        raise ValueError('No supported task for exchange')
    folder = Path(tempfile.mkdtemp(prefix='.ga-exchange-', dir=project))
    proposal = folder / 'selection.json'
    _print(dict(exchange=folder.name))
    receipt = result = None
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        with closing(_reader(database)) as db:
            db.execute('BEGIN')
            matched = list(_project_sessions(db, project, session=session))
            if [sid for sid, _ in matched] != [session]:
                raise ValueError('Task is no longer eligible')
            pending = _pending(db, session, trigger_source=matched[0][1])
        if receipt and (not pending or pending['turn_id'] != receipt['turn_id']):
            _print(sync(database, project, session, core, root, home=home))
            return 0 if result else 1
        if pending and not receipt:
            receipt = sync(database, project, session, core, root, receipt=True, home=home)
            receipt['ledger_revision'] = core.read_session_state(**owner)['ledger_revision']
            _publish(folder, 'receipt.json', receipt)
        if receipt and not result and proposal.exists():
            if proposal.resolve(strict=True) != proposal or not proposal.is_file() or proposal.stat().st_nlink != 1:
                raise ValueError('Unexpected selection path')
            with proposal.open('rb') as stream:
                raw = stream.read(16385)
            choice = _decode(raw) if len(raw) <= 16384 else None
            current = sync(database, project, session, core, root, receipt=True, home=home)
            if current['input_event_id'] != receipt['input_event_id']:
                raise ValueError('Changed open input')
            result = _register(core, owner, receipt, choice, home=home)
            if result:
                _publish(folder, 'result.json', result)
                _print(result)
        time.sleep(0.2)
    return 1


def watch(database, project, session, core, root, seconds, *, home=None):
    """Follow one task or tasks inserted after the first project snapshot. Keep no cursor on disk."""
    with closing(_reader(database)) as db:
        if session is None:
            # Include hidden, detached and moved tasks in the cutoff without reading their IDs or contents.
            db.execute('BEGIN')
            cutoff, = db.execute('SELECT coalesce(max(rowid),0) FROM sessions').fetchone()
            baseline = {sid for sid, _ in _project_sessions(db, project)}
            db.rollback()
            _print(dict(watching='project', profile=database.parent.name, baseline=len(baseline)))
        deadline = time.monotonic() + seconds if seconds else None
        previous = None
        synced_version: dict[str, int] = {}
        reported_errors: dict[str, tuple[int, str]] = {}
        while True:
            version, = db.execute('PRAGMA data_version').fetchone()
            if version != previous:
                tasks = [session] if session is not None else sorted(
                    {sid for sid, _ in _project_sessions(db, project, after=cutoff)} - baseline
                )
                retry_needed = False
                for task in tasks:
                    if synced_version.get(task) == version:
                        continue
                    try:
                        _print(sync(database, project, task, core, root, watch=True, home=home))
                        synced_version[task] = version
                        reported_errors.pop(task, None)
                    except (ledger_access.MigrationBarrierActive, OSError, sqlite3.Error) as exc:
                        if session is not None and isinstance(exc, ValueError):
                            raise
                        # N-02 / AS-4: keep previous unadvanced so transient errors retry on the next poll.
                        retry_needed = True
                        detail = str(exc) if type(exc) is ValueError else type(exc).__name__
                        if reported_errors.get(task) != (version, detail):
                            print('Aside task unavailable, retrying:', detail, file=sys.stderr, flush=True)
                            reported_errors[task] = (version, detail)
                    except ValueError as exc:
                        if session is not None:
                            raise
                        # A conflicting task must not stop collection for its neighbours.
                        detail = str(exc) if type(exc) is ValueError else type(exc).__name__
                        if reported_errors.get(task) != (version, detail):
                            print('Aside task skipped:', detail, file=sys.stderr, flush=True)
                            reported_errors[task] = (version, detail)
                        retry_needed = True
                if not retry_needed:
                    previous = version
            remaining = deadline - time.monotonic() if deadline else 0.5
            if remaining <= 0:
                return 0
            time.sleep(min(0.5, remaining))


def _lifetime_state(path, token):
    """Observe pending, active or stopped from one read across atomic enablement."""
    if path is None:
        return 'active'
    if not binding_validation.is_valid_token(token):
        return 'stopped'
    try:
        if path.is_symlink():
            return 'stopped'
        value = path.read_text(encoding='utf8').rstrip('\r\n')
    except (OSError, UnicodeError):
        return 'stopped'
    if value == token:
        return 'active'
    return 'pending' if value == 'pending:' + token else 'stopped'


def _profile_changes(
    database,
    baseline,
    since,
    previous,
    session,
    *,
    staged_turns: dict[str, dict[str, dict[str, str]]] | None = None,
    consented_sessions=frozenset(),
):
    """Release the database between polls so an app update can replace it, including on Windows."""
    staged_map = staged_turns or {}
    staged_new_tab = _staged_new_tab_session_ids(staged_map)
    existing_eligible = set(staged_map) | set(consented_sessions)
    changed = {}
    with closing(_reader(database, profile=True)) as db:
        db.execute('BEGIN')
        if baseline is None:
            _check_profile(db)
            # Rowids can change across a restore. Exclude unrelated existing IDs even if their flags change,
            # while keeping unfinalized staged turns and previously consented tasks-page sessions eligible (F-05, B-11).
            since, = db.execute('SELECT unixepoch()').fetchone()
            baseline = {row[0] for row in db.execute('SELECT id FROM sessions')}
        else:
            entries = _profile_sessions(
                db,
                since=since,
                session=session,
                staged_sessions=staged_new_tab,
                consented_sessions=existing_eligible,
            )
            if session is not None:
                entries = list(entries)
                if [sid for sid, _ in entries] != [session]:
                    raise ValueError('No unique supported task in this profile')
            for task, trigger_source in entries:
                if task in baseline and task not in existing_eligible:
                    continue
                rows = tuple(db.execute(_TURNS + ' ORDER BY id', (task,)))
                if trigger_source == 'new-tab' or (task in baseline and task not in consented_sessions):
                    # A receipt for an old task does not authorize historic or future turns.
                    staged_for_session = staged_map.get(task, {})
                    relevant_rows = tuple(
                        row for row in rows
                        if isinstance(row[0], str)
                        and staged_for_session.get(row[0], {}).get('trigger') == trigger_source
                    )
                    if not relevant_rows:
                        continue
                    pairs = _staged_pairs(relevant_rows, staged_for_session, trigger_source)
                    if not any(pair is not None for pair in pairs):
                        continue
                    version = hash(relevant_rows)
                    if previous.get(task) != version:
                        changed[task] = (version, pairs, None)
                    continue
                # The polling cache needs only a change key. Core checks native identity on replay.
                version = hash(rows)
                if (rows or session is not None) and previous.get(task) != version:
                    changed[task] = (
                        version,
                        [_completed(row, trigger_source=trigger_source) for row in rows],
                        _pending(db, task, trigger_source=trigger_source),
                    )
    return baseline, since, changed


def watch_profile(database, core, root, seconds, lifetime_file, lifetime_id, session, *, home=None):
    """Watch one exact profile without a persistent cursor or a database handle across polls."""
    deadline = time.monotonic() + seconds if seconds else None
    baseline = None if session is None else set()
    since = problem = None
    previous = {}
    reported_errors = {}
    profile = database.parent.name
    watch_scope = source_reference.text_digest(lifetime_id) if lifetime_id and session is None else None
    if lifetime_file is not None and home is not None:
        managed_file = home / '.ghost-alice' / 'adapters' / f'aside-{profile}.enabled'
        if lifetime_file == managed_file and _lifetime_state(lifetime_file, lifetime_id) != 'stopped':
            import atomic_write

            with closing(_reader(database, profile=True)) as reader:
                _check_profile(reader)
            barrier = ledger_access.read_migration_barrier(managed_file.parent.parent, strict=True)
            atomic_write.write_json(managed_file.with_suffix('.ready'), dict(
                pid=os.getpid(), lifetime_id=lifetime_id, ledger_root=str(Path(root).resolve()),
                generation=barrier['generation'] if barrier else None))
    while True:
        state = _lifetime_state(lifetime_file, lifetime_id)
        if state == 'stopped':
            return 0
        if state == 'pending':
            remaining = deadline - time.monotonic() if deadline else 0.1
            if remaining <= 0:
                return 0
            time.sleep(min(0.1, remaining))
            continue
        try:
            initial = baseline is None
            staged = _staged_turns(root, profile)
            consented = _consented_tasks_page_sessions(root, profile, watch_scope)
            baseline, since, changed = _profile_changes(
                database,
                baseline,
                since,
                previous,
                session,
                staged_turns=staged,
                consented_sessions=consented,
            )
            if initial:
                _print(dict(watching='profile', profile=profile, baseline=len(baseline)))
            for task, (version, pairs, pending) in changed.items():
                if _lifetime_state(lifetime_file, lifetime_id) != 'active':
                    return 0
                try:
                    result = _record(database, task, core, root, pairs, pending, home=home,
                                     profile_watch=session is None, watch_scope=watch_scope)
                    if session is not None or result.get('recorded', 0) > 0 or 'input_event_id' in result:
                        _print(result)
                    # AS-4: advance cursor ONLY after _record succeeds!
                    previous[task] = version
                    reported_errors.pop(task, None)
                except ledger_access.MigrationBarrierActive:
                    if session is not None:
                        raise
                    raise
                except ValueError as exc:
                    if session is not None:
                        raise
                    detail = str(exc) if type(exc) is ValueError else type(exc).__name__
                    if reported_errors.get(task) != (version, detail):
                        print('Aside task skipped:', detail, file=sys.stderr, flush=True)
                        reported_errors[task] = (version, detail)
            problem = None
        except (OSError, sqlite3.Error, ValueError) as exc:
            if session is not None and isinstance(exc, ValueError):
                raise
            # A lock, migration barrier or missing file must not reset the initial snapshot or advance previous.
            detail = str(exc) if type(exc) is ValueError else type(exc).__name__
            if detail != problem:
                print('Aside profile unavailable, retrying:', detail, file=sys.stderr, flush=True)
            problem = detail
        remaining = deadline - time.monotonic() if deadline else 0.5
        if remaining <= 0:
            return int(problem is not None)
        time.sleep(min(0.5, remaining))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True, help='Local Aside profile number')
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--list', action='store_true', help='List eligible session IDs without reading task bodies')
    selection.add_argument('--session-id', help='Exact task ID')
    selection.add_argument('--watch-project', action='store_true', help='Follow new project tasks until interrupted')
    selection.add_argument('--watch-profile', action='store_true', help='Follow new tasks across this profile')
    selection.add_argument('--check-profile', action='store_true', help='Check the profile schema without recording')
    parser.add_argument('--all-projects', action='store_true', help='Scope --list or --session-id to this profile')
    parser.add_argument('--lifetime-file', type=Path, help='Stop --watch-profile when this file changes or disappears')
    parser.add_argument('--lifetime-id', help='Expected installation token in --lifetime-file')
    parser.add_argument('--watch', action='store_true', help='Follow the selected task until interrupted')
    parser.add_argument('--watch-seconds', type=float, help='Stop the watcher after this many seconds')
    parser.add_argument('--receipt', action='store_true', help='Record the one open input of the selected task')
    parser.add_argument('--exchange', action='store_true', help='One explicit selection via project JSON files')
    args = parser.parse_args()
    if args.all_projects and (args.exchange or not (args.list or args.session_id)):
        parser.error('Use --all-projects with --list or --session-id, without --exchange')
    if args.lifetime_file is not None or args.lifetime_id is not None:
        if not (args.watch_profile and args.lifetime_file and args.lifetime_file.is_absolute() and args.lifetime_id):
            parser.error('Use an absolute --lifetime-file and --lifetime-id together with --watch-profile')
    if args.exchange and not (args.session_id and args.watch and args.watch_seconds):
        parser.error('Use --exchange with --session-id, --watch and --watch-seconds')
    if not binding_validation.is_valid_profile_id(args.profile):
        parser.error('Use a canonical numeric profile (0 or non-zero digits without leading zeros)')
    if (args.watch or args.receipt) and (not args.session_id or (args.watch and args.receipt)):
        parser.error('Use --watch or --receipt only with an exact --session-id')
    if args.watch_seconds is not None and (not (args.watch or args.watch_project or args.watch_profile)
            or not math.isfinite(args.watch_seconds) or args.watch_seconds <= 0):
        parser.error('Use a positive finite --watch-seconds with --watch, --watch-project or --watch-profile')

    folder = Path(__file__).resolve().parent
    try:
        home, rebased = _resolve_home()
        install_home, expected_ghost = _managed_install_roots(home)
        expected_ledger = ledger_access.managed_adapter_root(expected_ghost, 'aside')
        if rebased:
            # AS-3: check binding conflicts on the original environment BEFORE rebasing HOME/USERPROFILE.
            pre_conflicts = binding_validation.validate_binding_conflicts(
                os.environ,
                expected_ghost_root=expected_ghost,
                expected_ledger_root=expected_ledger,
                expected_platform='aside',
            )
            if pre_conflicts:
                raise ValueError('Binding conflict prevents Aside home rebase: ' + '; '.join(pre_conflicts))
            os.environ['HOME'] = str(home)
            raw_userprofile = os.environ.get('USERPROFILE', '').strip()
            if raw_userprofile and _is_aside_virtual_home(Path(raw_userprofile)):
                os.environ['USERPROFILE'] = str(home)
        # AS-3 / B-07: verify installed binding coordinates before accessing config, profile or ledger.
        post_conflicts = binding_validation.validate_binding_conflicts(
            os.environ,
            expected_home=install_home or home,
            expected_ghost_root=expected_ghost,
            expected_ledger_root=expected_ledger,
            expected_platform='aside',
        )
        if post_conflicts:
            raise ValueError('Binding conflict prevents Aside sync: ' + '; '.join(post_conflicts))
        db = home / '.aside' / 'u' / args.profile / 'state.db'
        if args.check_profile:
            with closing(_reader(db, profile=True)) as reader:
                reader.execute('BEGIN')
                _check_profile(reader)
            _print(dict(profile=args.profile, status='compatible'))
            return 0
        core = ledger_access.load_ledger()
        root = expected_ledger or core.default_root()
        project = None if args.all_projects else folder.parent.parent
        if args.watch_profile or (args.all_projects and args.watch):
            return watch_profile(db, core, root, args.watch_seconds, args.lifetime_file, args.lifetime_id,
                                 args.session_id, home=home)
        if args.exchange:
            return exchange_one(db, project, args.session_id, core, root, args.watch_seconds, home=home)
        if args.watch or args.watch_project:
            return watch(db, project, args.session_id, core, root, args.watch_seconds, home=home)
        _print(sync(db, project, args.session_id, core, root, receipt=args.receipt, home=home))
        return 0
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError, sqlite3.Error, RecursionError) as exc:
        detail = str(exc) if type(exc) is ValueError else type(exc).__name__
        print('Aside sync failed:', detail, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

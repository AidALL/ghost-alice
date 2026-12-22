"""Read Aside tasks from an explicitly selected profile and the installed project."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import re
import sqlite3
import sys
import time


_INVALID_TEXT = object()


def _sqlite_text(raw):
    # sqlite3 otherwise aborts iteration and includes part of the message in its exception.
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return _INVALID_TEXT


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Ambiguous Aside JSON object')
    return result


def _decode(raw):
    """Reject ambiguous fields and isolate malformed JSON to its source row."""
    try:
        return json.loads(raw, object_pairs_hook=_unique_object)
    except (TypeError, ValueError, RecursionError):
        return None


def _project_sessions(db, project, *, after=None, session=None):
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
        trigger = _decode(raw)
        if (isinstance(trigger, dict) and trigger.get('type') == 'user'
                and trigger.get('source') == 'tasks-page' and isinstance(sid, str) and sid):
            yield sid


def _valid_text(value):
    # Python's JSON decoder accepts lone surrogates that SQLite cannot store as UTF-8.
    return isinstance(value, str) and value.strip() and not re.search(r'[\ud800-\udfff]', value)


def _input(row):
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
        return dict(turn_id=turn, trigger='tasks-page', prompt=prompt)


def _completed(row):
    finished = row[3]
    if type(finished) is not int or finished <= 0:
        return None
    incoming = _input(row)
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


def _pending(db, session):
    # A malformed second open row also rules out issuing a receipt. Never pick the last row.
    rows = db.execute(_TURNS + ' AND finished_at IS NULL AND aborted_at IS NULL LIMIT 2', (session,)).fetchall()
    if len(rows) != 1 or (rows[0][2] is not None and _decode(rows[0][2]) != []):
        return None
    incoming = _input(rows[0])
    if incoming and db.execute('SELECT count(*) FROM session_turns WHERE session_id=? AND turn_id=?',
                               (session, incoming['turn_id'])).fetchone()[0] == 1:
        return incoming


def _reader(database):
    db = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
    db.text_factory = _sqlite_text
    db.execute('PRAGMA query_only=ON')
    return db


def sync(database, project, session, core, root, *, receipt=False, watch=False):
    """Close the host read snapshot before opening the ledger write transaction."""
    with closing(_reader(database)) as db:
        db.execute('BEGIN')
        ids = sorted(_project_sessions(db, project, session=session))
        if session is None:
            return ids
        if ids != [session]:
            raise ValueError('No unique supported task in this project')
        pending = _pending(db, session) if receipt or watch else None
        if receipt and not pending:
            raise ValueError('No unique supported open turn in this task')
        pairs = [] if receipt else [_completed(row) for row in db.execute(_TURNS + ' ORDER BY id', (session,))]
    recorded = 0
    skipped = pairs.count(None)
    if pending or len(pairs) > skipped:
        with core.storage_transaction(root) as transaction:
            owner = dict(root=root, platform='aside', session_id=session,
                         source_profile=database.parent.name, transaction=transaction)
            for pair in pairs:
                if pair:
                    recorded += core.record_host_turn(**owner, **pair)
            if pending:
                staged = core.record_host_input(**owner, **pending)
                if receipt:
                    return staged
    result = dict(session_id=session, recorded=recorded, unchanged=len(pairs) - skipped - recorded, skipped=skipped)
    if pending:
        result.update(input_event_id=staged['input_event_id'], skipped=skipped - 1)
    return result


def _print(result):
    print(json.dumps(result), flush=True)


def _register(core, owner, receipt, choice):
    """One explicitly selected execution unit. No file references or command strings."""
    fields = {'input_event_id', 'current_goal', 'work_unit_id', 'criterion', 'boundary_ref', 'reason'}
    if (not isinstance(choice, dict) or set(choice) != fields or choice['input_event_id'] != receipt['input_event_id']
            or not all(_valid_text(v) and len(v) <= 1024 for v in choice.values())):
        return None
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
    if folder.resolve(strict=True) != folder:
        raise ValueError('Unexpected exchange path')
    with (folder / name).open('x', encoding='utf8') as output:
        json.dump(payload, output)


def exchange_one(database, project, session, core, root, seconds):
    """Exchange JSON with one selected task when the model only has project file tools."""
    import tempfile

    owner = dict(root=root, platform='aside', session_id=session)
    if session not in sync(database, project, None, core, root):
        raise ValueError('No supported task for exchange')
    folder = Path(tempfile.mkdtemp(prefix='.ga-exchange-', dir=project))
    proposal = folder / 'selection.json'
    _print(dict(exchange=folder.name))
    receipt = result = None
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        with closing(_reader(database)) as db:
            db.execute('BEGIN')
            if list(_project_sessions(db, project, session=session)) != [session]:
                raise ValueError('Task is no longer eligible')
            pending = _pending(db, session)
        if receipt and (not pending or pending['turn_id'] != receipt['turn_id']):
            _print(sync(database, project, session, core, root))
            return 0 if result else 1
        if pending and not receipt:
            receipt = sync(database, project, session, core, root, receipt=True)
            receipt['ledger_revision'] = core.read_session_state(**owner)['ledger_revision']
            _publish(folder, 'receipt.json', receipt)
        if receipt and not result and proposal.exists():
            if proposal.resolve(strict=True) != proposal or not proposal.is_file() or proposal.stat().st_nlink != 1:
                raise ValueError('Unexpected selection path')
            with proposal.open('rb') as stream:
                raw = stream.read(16385)
            choice = _decode(raw) if len(raw) <= 16384 else None
            current = sync(database, project, session, core, root, receipt=True)
            if current['input_event_id'] != receipt['input_event_id']:
                raise ValueError('Changed open input')
            result = _register(core, owner, receipt, choice)
            if result:
                _publish(folder, 'result.json', result)
                _print(result)
        time.sleep(0.2)
    return 1


def watch(database, project, session, core, root, seconds):
    """Follow one task or tasks inserted after the first project snapshot. Keep no cursor on disk."""
    with closing(_reader(database)) as db:
        if session is None:
            # Include hidden, detached and moved tasks in the cutoff without reading their IDs or contents.
            db.execute('BEGIN')
            cutoff, = db.execute('SELECT coalesce(max(rowid),0) FROM sessions').fetchone()
            baseline = set(_project_sessions(db, project))
            db.rollback()
            _print(dict(watching='project', profile=database.parent.name, baseline=len(baseline)))
        deadline = time.monotonic() + seconds if seconds else None
        previous = None
        while True:
            version, = db.execute('PRAGMA data_version').fetchone()
            if version != previous:
                previous = version
                tasks = [session] if session is not None else sorted(set(
                    _project_sessions(db, project, after=cutoff)) - baseline)
                for task in tasks:
                    try:
                        _print(sync(database, project, task, core, root, watch=True))
                    except ValueError as exc:
                        if session is not None:
                            raise
                        # A conflicting task must not stop collection for its neighbours.
                        print('Aside task skipped:', str(exc) if type(exc) is ValueError else type(exc).__name__,
                              file=sys.stderr, flush=True)
            remaining = deadline - time.monotonic() if deadline else 0.5
            if remaining <= 0:
                return 0
            time.sleep(min(0.5, remaining))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True, help='Local Aside profile number')
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--list', action='store_true', help='List eligible session IDs without reading task bodies')
    selection.add_argument('--session-id', help='Exact task ID in this project')
    selection.add_argument('--watch-project', action='store_true', help='Follow new project tasks until interrupted')
    parser.add_argument('--watch', action='store_true', help='Follow the selected task until interrupted')
    parser.add_argument('--watch-seconds', type=float, help='Stop the watcher after this many seconds')
    parser.add_argument('--receipt', action='store_true', help='Record the one open input of the selected task')
    parser.add_argument('--exchange', action='store_true', help='One explicit selection via project JSON files')
    args = parser.parse_args()
    if args.exchange and not (args.session_id and args.watch and args.watch_seconds):
        parser.error('Use --exchange with --session-id, --watch and --watch-seconds')
    if not re.fullmatch('[0-9]+', args.profile):
        parser.error('Use a numeric profile')
    if (args.watch or args.receipt) and (not args.session_id or (args.watch and args.receipt)):
        parser.error('Use --watch or --receipt only with an exact --session-id')
    if args.watch_seconds is not None and (not (args.watch or args.watch_project)
            or not math.isfinite(args.watch_seconds) or args.watch_seconds <= 0):
        parser.error('Use a positive finite --watch-seconds with --watch or --watch-project')
    folder = Path(__file__).resolve().parent
    sys.path.insert(0, str(folder.parent / 'skills/_shared'))
    import install_destination
    import ledger_access

    try:
        home = install_destination.home_directory().resolve()
        db = home / '.aside' / 'u' / args.profile / 'state.db'
        if db.resolve(strict=True) != db:
            raise ValueError('Unexpected Aside database location')
        core = ledger_access.load_ledger()
        root = core.default_root()
        if args.exchange:
            return exchange_one(db, folder.parent.parent, args.session_id, core, root, args.watch_seconds)
        if args.watch or args.watch_project:
            return watch(db, folder.parent.parent, args.session_id, core, root, args.watch_seconds)
        _print(sync(db, folder.parent.parent, args.session_id, core, root, receipt=args.receipt))
        return 0
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError, sqlite3.Error, RecursionError) as exc:
        detail = str(exc) if type(exc) is ValueError else type(exc).__name__
        print('Aside sync failed:', detail, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

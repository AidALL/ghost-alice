"""Read finished Aside task turns from one selected project and session."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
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


def _project_sessions(db, project):
    """Match both project ownership and the session's own working directory."""
    rows = db.execute("""SELECT s.id,s.trigger,s.cwd,p.workspace_path FROM sessions s
        JOIN projects p ON s.project_id=p.id WHERE s.parent_id IS NULL AND s.branched_from IS NULL
        AND s.detached_from_project=0 AND s.incognito=0 AND s.ephemeral=0""")
    for sid, raw, cwd, workspace in rows:
        if not all(isinstance(value, str) and Path(value) == project for value in (cwd, workspace)):
            continue
        trigger = _decode(raw)
        if (isinstance(trigger, dict) and trigger.get('type') == 'user'
                and trigger.get('source') == 'tasks-page' and isinstance(sid, str) and sid):
            yield sid


def _completed(row):
    if _INVALID_TEXT in row:
        return None
    turn, raw_input, raw_reply, finished, aborted, resumes, steering = row
    if not finished or aborted is not None or resumes != 0:
        return None
    if _decode(steering) != []:
        return None
    inputs, finals = _decode(raw_input), _decode(raw_reply)
    if (not isinstance(inputs, list) or not all(isinstance(item, dict)
            and item.get('role') in ('system-message', 'user') for item in inputs)
            or not isinstance(finals, list) or len(finals) != 1 or not isinstance(finals[0], dict)):
        return None
    users = [item for item in inputs if item['role'] == 'user']
    if len(users) != 1 or users[0].get('truncated'):
        return None
    prompt = users[0].get('content')
    final = finals[0]
    parts, response = final.get('content'), final.get('responseId')
    if (final.get('role') != 'assistant' or final.get('stopReason') != 'stop' or final.get('truncated')
            or not isinstance(parts, list) or not all(isinstance(p, dict) and p.get('type') == 'text'
                and isinstance(p.get('text'), str) and not p.get('truncated') for p in parts)):
        return None
    text = ''.join(p['text'] for p in parts)
    # Python's JSON decoder accepts lone surrogates that SQLite cannot store as UTF-8.
    if not all(isinstance(s, str) and s.strip() and not re.search(r'[\ud800-\udfff]', s)
               for s in (turn, prompt, response, text)):
        return None
    return dict(turn_id=turn, trigger='tasks-page', prompt=prompt, response_id=response, text=text)


def sync(database, project, session, core, root):
    """Close the host read snapshot before opening the ledger write transaction."""
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        db.text_factory = _sqlite_text
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        ids = sorted(_project_sessions(db, project))
        if session is None:
            return ids
        if ids.count(session) != 1:
            raise ValueError('No unique supported task in this project')
        rows = db.execute("""SELECT turn_id,user_message,final_assistant_message,finished_at,
            aborted_at,resume_attempts,steering_messages FROM session_turns WHERE session_id=? ORDER BY id""",
            (session,))
        pairs = [_completed(row) for row in rows]
    recorded = 0
    skipped = pairs.count(None)
    if len(pairs) > skipped:
        with core.storage_transaction(root) as transaction:
            for pair in pairs:
                if pair:
                    recorded += core.record_host_turn(root=root, platform='aside', session_id=session,
                                                      source_profile=database.parent.name, transaction=transaction,
                                                      **pair)
    return dict(session_id=session, recorded=recorded, unchanged=len(pairs) - skipped - recorded, skipped=skipped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True, help='Local Aside profile number')
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--list', action='store_true', help='List eligible session IDs without reading task bodies')
    selection.add_argument('--session-id', help='Exact task ID in this project')
    parser.add_argument('--watch', action='store_true', help='Repeat every five seconds until interrupted')
    args = parser.parse_args()
    if not re.fullmatch('[0-9]+', args.profile) or (args.watch and args.list):
        parser.error('Use a numeric profile and select a session for --watch')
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
        while True:
            result = sync(db, folder.parent.parent, args.session_id, core, root)
            print(json.dumps(result), flush=True)
            if not args.watch:
                return 0
            time.sleep(5)
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError, sqlite3.Error, RecursionError) as exc:
        detail = str(exc) if type(exc) is ValueError else type(exc).__name__
        print('Aside sync failed:', detail, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

"""Translate a Codex host turn into archival facts, never a human input."""
import json
from pathlib import Path
import re

from codex_transcript_adapter import row_link_key
from native_transcript import codex_home, codex_session_owner, codex_transcript_path, is_codex_user_message
from source_reference import io_path

_TOOLS = {'app_tool_create_thread': 'create_thread', 'app_tool_send_message': 'send_message_to_thread'}
_RESUME = 'resume_interrupted_task'
_UUID = r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}'
_HEAD = re.compile(r'<codex_delegation>\r?\n  <source_thread_id>(' + _UUID + r')</source_thread_id>\r?\n  <input>')
_TAIL = re.compile(r'</input>\r?\n</codex_delegation>(?:\r?\n)?\Z')


def delegation_envelope(output):
    """The wrapper reports a source. Preserve all literal text between its outer delimiters."""
    head = _HEAD.match(output)
    if not head:
        return None, None, 'malformed'
    tail = _TAIL.search(output, head.end())
    if tail is None:
        return head[1], output[head.end():], 'truncated'
    return head[1], output[head.end():tail.start()], 'complete'


def _id(value):
    return value if isinstance(value, str) and value.strip() else None


def _turn(stream, session, turn):
    """Keep only the requested task and reject ambiguous or inherited session boundaries."""
    header = json.loads(stream.readline())
    if (codex_session_owner([header]) != session or header['payload'].get('session_id', session) != session
            or header['payload'].get('forked_from_id') is not None):
        return None, []
    attribution, items, closed = None, [], False
    for line in stream:
        # Older turns often contain very large tool results. Skip them without decoding their bodies.
        if (closed or attribution is None) and b'task_started' not in line and b'session_meta' not in line:
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or row.get('type') == 'session_meta':
            return None, []
        payload = row.get('payload')
        if not isinstance(payload, dict):
            continue
        if row.get('type') == 'event_msg' and payload.get('type') == 'task_started':
            if payload.get('turn_id') != turn:
                closed = attribution is not None
                continue
            if attribution is not None:
                return None, []
            attribution = payload.get('turn_attribution')
            if not isinstance(attribution, dict) or attribution.get('turn_id') != turn:
                return None, []
            if attribution.get('turn_trigger') not in (*_TOOLS, _RESUME):
                return None, []
        elif not attribution or closed:
            continue
        elif row.get('type') == 'response_item':
            if (payload.get('namespace') == 'codex_app' or payload.get('phase') == 'final_answer'
                    or is_codex_user_message(payload)):
                items.append(payload)
        elif row.get('type') == 'event_msg':
            if payload.get('type') in ('turn_aborted', 'user_message'):
                items.append(dict(interrupted=True))
            if payload.get('type') == 'task_complete':
                closed = True
    return attribution, items


def _observation(attr, items, turn, answer):
    trigger = attr['turn_trigger']
    parent = _id(attr.get('parent_turn_id'))
    requests, finals = {}, []
    conflict = False
    for item in items:
        if item.get('interrupted') or is_codex_user_message(item):
            conflict = True
        elif item.get('type') == 'message' and item.get('role') == 'assistant' and item.get('phase') == 'final_answer':
            if not _id(item.get('id')) or item not in finals:
                finals.append(item)
        elif (item.get('type') == 'function_call_output' and item.get('namespace') == 'codex_app'
              and item.get('name') in _TOOLS.values()):
            event = _id(item.get('id'))
            if (not event or row_link_key(item) != turn or item.get('name') != _TOOLS.get(trigger)
                    or not isinstance(item.get('output'), str) or (finals and event not in requests)):
                conflict = True
                continue
            sender, text, status = delegation_envelope(item['output'])
            if item.get('truncated') is True and status == 'complete':
                status = 'truncated'
            request = dict(event_id=event, source_session_id=sender, parent_turn_id=parent,
                           turn_id=turn, trigger=trigger, text=text, status=status)
            if requests.setdefault(event, request) != request:
                conflict = True
    final = finals[0] if len(finals) == 1 else {}
    content = final.get('content')
    if (row_link_key(final) == turn and isinstance(content, list) and content
            and all(isinstance(part, dict) and part.get('type') == 'output_text'
                    and isinstance(part.get('text'), str) for part in content)
            and ''.join(part['text'] for part in content) == answer):
        final_id = _id(final.get('id'))
    else:
        final_id = None
    result = dict(turn_id=turn, trigger=trigger, parent_turn_id=parent, requests=list(requests.values()),
                  reply_event_id=final_id, kind='unknown', status='insufficient-evidence')
    if not finals and not conflict and len(requests) == 1:
        result['status'] = 'final-pending'
    if final_id and not conflict:
        if trigger == _RESUME:
            result.update(kind='resume', status='resumed')
        elif len(requests) == 1 and result['requests'][0]['status'] != 'malformed':
            result.update(kind='delegation', status='host-attribution')
    return result


def observe(source, hook, session, turn, answer):
    """Use the Stop text only. A transcript can substantiate its origin, never supply a missing answer."""
    if not turn or not re.fullmatch(_UUID, session):
        return None
    try:
        home = Path(codex_home(source))
        if not home.is_absolute():
            return None
        path = hook.get('transcript_path')
        if path is None:
            path = codex_transcript_path(str(home), session)
        if not isinstance(path, str) or not Path(path).is_absolute():
            return None
        path = Path(path).resolve(strict=True)
        if not path.name.endswith('-' + session + '.jsonl') or not any(
                path.is_relative_to((home / area).resolve()) for area in ('sessions', 'archived_sessions')):
            return None
        with io_path(path).open('rb') as stream:
            attr, items = _turn(stream, session, turn)
        if attr:
            record = _observation(attr, items, turn, answer)
            json.dumps(record, ensure_ascii=False).encode('utf-8')
            return record
    except (OSError, ValueError, RecursionError, RuntimeError):
        # Missing or incomplete native evidence must not cost the independent Stop record.
        return None


def capture_named(source, core, root, platform, session_id, turn, key):
    """Observe one selected turn. Only a named Stop can supply a previously delivered answer."""
    if platform != 'codex' or not core.storage_is_initialized(root):
        raise ValueError('An initialized Codex ledger is required')
    answer = None
    if key is not None:
        answer = core.reply_traces(root=root, platform=platform, session_id=session_id, reply_key=key)[0]['text']
    origin = observe(source, {}, session_id, turn, answer)
    if not origin or not origin['requests']:
        raise ValueError('No verifiable delegation in this turn')
    return core.record_delegation(root=root, platform=platform, session_id=session_id, origin=origin, reply_key=key)

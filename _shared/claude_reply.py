"""Bind the answer supplied with Claude Stop to one native human input."""
from collections.abc import Mapping
import json
import os
from pathlib import Path

import claude_context_adapter as adapter
from native_transcript import native_input_actor
from session_identity import is_exact, session_candidates
from source_reference import io_path


def _agent(row):
    return any(row.get(k) for k in ('agent_id', 'agent_type', 'agentId', 'agentType', 'isSidechain'))


def _prompt(row, prompt_id):
    """Claude can reuse promptId. Only the user row UUID identifies the ledger input."""
    turn = row.get('promptId')
    if (not is_exact(turn) or row.get('turnPromptId', turn) != turn
            or (prompt_id is not None and prompt_id != turn)
            or not adapter.can_bind_input(row) or native_input_actor(row) != 'human'):
        return None
    content = row['message']['content']
    if isinstance(content, list) and len(content) == 1:
        block = content[0]
        if isinstance(block, dict) and block.get('type') == 'text':
            content = block.get('text')
    if isinstance(content, str) and content.strip():
        return dict(turn_id=turn, prompt=content, link_key=adapter.row_link_key(row))
    return None


def _final(row, text):
    message = row.get('message')
    if (not isinstance(message, dict) or message.get('role') != 'assistant'
            or message.get('stop_reason') != 'end_turn' or row.get('isApiErrorMessage')):
        return False
    content = message.get('content')
    return (isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict)
            and content[0].get('type') == 'text' and content[0].get('text') == text)


def _context(row):
    """Allow host context between the prompt and its reply, excluding any new delivery or tool."""
    attachment = row.get('attachment')
    return (isinstance(attachment, dict)
            and attachment.get('type') in (
                'hook_success', 'hook_system_message', 'hook_additional_context', 'prompt_snapshot',
                'environment', 'model', 'deferred_tools_delta', 'agent_listing_delta', 'mcp_instructions_delta',
                'skill_listing', 'auto_mode', 'instructions', 'session_context', 'date', 'credential_org',
                'remote_session_change', 'deferred_tools_record')
            and attachment.get('hookEvent') in (None, 'UserPromptSubmit', 'Stop'))


def _unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('Ambiguous Claude transcript row')
    return obj


def _chain(stream, session, prompt_id, text):
    """Follow the latest uninterrupted parent chain, retaining no earlier message bodies."""
    seen = set()
    previous = candidate = None
    for line in stream:
        if not line.endswith(b'\n'):
            return None
        row = json.loads(line.decode('utf-8'), object_pairs_hook=_unique_fields)
        if not isinstance(row, dict) or row.get('sessionId', session) != session:
            return None
        kind = row.get('type')
        if not isinstance(kind, str):
            return None
        if 'uuid' not in row and kind not in ('user', 'assistant', 'attachment', 'system'):
            # Request metadata and file snapshots are outside the conversation chain.
            if kind in ('queue-operation', 'call-started', 'tools-used', 'tool_use', 'tool_result'):
                candidate = None
            continue
        key = adapter.row_link_key(row)
        if not is_exact(key) or key in seen or not adapter.owns_row(row, session):
            return None
        if (row.get('isSidechain') is not False or _agent(row)
                or row.get('isMeta') or adapter.is_transcript_only(row)):
            candidate = None
        elif kind == 'user':
            candidate = _prompt(row, prompt_id) if row.get('parentUuid') == previous else None
        elif candidate is not None:
            turn = candidate['turn_id']
            if (row.get('parentUuid') != previous or row.get('promptId', turn) != turn
                    or row.get('turnPromptId', turn) != turn):
                candidate = None
            elif kind == 'assistant' and 'reply_event_id' not in candidate and _final(row, text):
                candidate['reply_event_id'] = key
            elif not ((kind == 'attachment' and _context(row))
                      or (kind == 'system' and row.get('subtype') == 'stop_hook_summary'
                          and 'reply_event_id' in candidate)):
                candidate = None
        seen.add(key)
        previous = key
    return candidate if candidate and 'reply_event_id' in candidate else None


def origin(payload, session_id, text, *, source=None):
    """Return native coordinates for a direct Stop answer. Core checks the ledger separately."""
    if (not isinstance(payload, Mapping) or payload.get('hook_event_name') != 'Stop' or _agent(payload)
            or not is_exact(session_id) or payload.get('session_id') != session_id
            or any(value != session_id for value in session_candidates('claude', payload))
            or not isinstance(text, str) or not text.strip() or payload.get('last_assistant_message') != text
            or any(payload.get(k, text) != text for k in ('lastAssistantMessage', 'prompt_response', 'promptResponse'))):
        return None
    try:
        supplied = adapter.hook_transcript_path(payload)
        if not supplied or payload.get('transcriptPath', supplied) != supplied:
            return None
        path = Path(supplied)
        home = adapter.claude_home(os.environ if source is None else source)
        if (path.name != session_id + '.jsonl' or path.parent.parent != Path(home).resolve(strict=True) / 'projects'
                or str(path) != adapter.native_path(home, session_id) or path.resolve(strict=True) != path):
            return None
        with io_path(path).open('rb') as stream:
            result = _chain(stream, session_id, payload.get('prompt_id'), text)
        if result:
            result['prompt'].encode('utf-8')
            return result
    except (OSError, ValueError, RuntimeError):
        # An unreadable or incomplete transcript supplies no evidence for this Stop.
        return None
    return None

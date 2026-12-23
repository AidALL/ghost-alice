"""Native transcript boundaries for input attribution and conversation lookup.

Dependencies: Python standard library. Core code classifies rows by the host's
delivery and origin markers, which do not prove a human sender.
"""
from __future__ import annotations

import copy
import glob
import json
import os
from pathlib import Path

import install_destination
from source_reference import io_path, matches_input, text_digest
from text_lines import committed_length

# Host entrypoints whose SDK-started turns Core reads as non-human context.
SDK_ENTRYPOINTS = frozenset({'sdk-cli', 'claude-desktop'})
# Every key Claude desktop 2.1.295-2.1.299 writes on an app event delivered
# while Claude works; its prompt is text. Its marker is the missing origin, so any
# other key or prompt shape keeps the row unknown instead of removing a human
# input's authority.
APP_EVENT_KEYS = frozenset({'type', 'commandMode', 'prompt', 'source_uuid', 'timestamp', 'delivery_id'})


def codex_home(source):
    """Codex's data folder as text: the Ghost-ALICE override, then CODEX_HOME, then `.codex` under the user's home."""
    return (source.get('GHOST_ALICE_CODEX_DIR') or source.get('CODEX_HOME')
            or str(install_destination.home_directory(source) / '.codex'))


def codex_session_owner(rows):
    """Read the owning header and its explicit inherited fork chain, without inferring a sender."""
    owner, permitted = None, set()
    for row in rows:
        if not isinstance(row, dict) or row.get('type') != 'session_meta':
            continue
        payload = row.get('payload')
        identity = payload.get('id') if isinstance(payload, dict) else None
        if not isinstance(identity, str) or not identity or (owner is not None and identity not in permitted):
            raise ValueError('Native Codex transcript owner is invalid or conflicting')
        if owner is None:
            owner = identity
        permitted.add(identity)
        parent = payload.get('forked_from_id')
        if parent is not None:
            if not isinstance(parent, str) or not parent:
                raise ValueError('Native Codex fork identity is invalid')
            permitted.add(parent)
    return owner


def codex_item(value):
    """Copy one native response payload without its host-only passthrough metadata."""
    result = copy.deepcopy(value)
    result.pop('internal_chat_message_metadata_passthrough', None)
    return result



def is_codex_user_message(item):
    """Identify user-message candidates; callers bind their text and any required turn markers."""
    if not isinstance(item, dict) or item.get('type') != 'message' or item.get('role') != 'user':
        return False
    metadata = item.get('internal_chat_message_metadata_passthrough')
    kinds = metadata.get('content_item_kinds') if isinstance(metadata, dict) else None
    return kinds is None or (isinstance(kinds, list) and 'user.text' in kinds)



def codex_input_text(item):
    """Project input_text blocks as text without changing the original mixed content."""
    content = item.get('content') if isinstance(item, dict) else None
    texts = [part.get('text') for part in content
             if isinstance(part, dict) and part.get('type') == 'input_text'] if isinstance(content, list) else []
    if not texts or any(not isinstance(text, str) for text in texts):
        return None
    return ''.join(texts)



def correlate_prompt_index(native, wire, input_record):
    """Map one native prompt to wire order; later prompts cannot impersonate that input.

    Both arguments contain (coordinate, full-message fingerprint) pairs. Their
    callers own host normalization and the input's recorded content binding.
    """
    original = next((fingerprint for record, fingerprint in native if record == input_record), None)
    if original is None:
        raise ValueError('The bound native prompt is unavailable')
    later = [fingerprint for record, fingerprint in native if record > input_record]
    if original in later:
        raise ValueError('The bound input and a later prompt have the same full message')
    cursor = len(later)
    for index, fingerprint in reversed(wire):
        if fingerprint == original:
            return index
        position = next((n for n in range(cursor - 1, -1, -1) if later[n] == fingerprint), None)
        if position is None:
            break
        cursor = position
    raise ValueError('Wire messages do not identify the bound native input')


def transcript_candidates(folder, pattern):
    """Search even deeply nested transcripts, returning the host's path spelling."""
    physical = io_path(folder, walk=True)
    for match in physical.rglob(pattern):
        yield folder / match.relative_to(physical)


def codex_transcript_path(platform_dir, session_id, *, model_provider=None):
    """Find one native transcript and inspect only its owning header."""
    if (not isinstance(platform_dir, str) or not Path(platform_dir).is_absolute()
            or not isinstance(session_id, str) or not session_id):
        return None
    matches = []
    for area in ('sessions', 'archived_sessions'):
        matches.extend(transcript_candidates(Path(platform_dir) / area, '*-' + glob.escape(session_id) + '.jsonl'))
    if len(matches) != 1:
        return None
    path = matches[0]
    try:
        with io_path(path).open('rb') as stream:
            header = json.loads(stream.readline())
        if (codex_session_owner([header]) != session_id
                or (model_provider is not None and header['payload'].get('model_provider') != model_provider)):
            return None
    except (OSError, ValueError):
        return None
    return str(path.resolve())

def _peer_hand_back(origin):
    return (isinstance(origin, dict) and origin.get('kind') == 'peer' and origin.get('handback') is True
            and isinstance(origin.get('senderTaskId'), str) and bool(origin['senderTaskId'])
            and origin.get('from') == origin['senderTaskId'])


def is_task_notification(entry):
    message = entry.get('attachment') if entry.get('type') == 'attachment' else entry
    if not isinstance(message, dict):
        return False
    origin = message.get('origin')
    if _peer_hand_back(origin) and (
            (entry.get('type') == 'user' and entry.get('promptSource') == 'system'
             and entry.get('turnOrigin') == 'peer')
            or (entry.get('type') == 'attachment' and message.get('type') == 'queued_command'
                and message.get('commandMode') == 'prompt')):
        return True
    native_origin = (isinstance(origin, dict) and origin.get('kind') == 'task-notification'
                     and origin.get('producer') == 'session-task')
    return native_origin and (
        (entry.get('type') == 'user' and entry.get('promptSource') == 'system'
         and entry.get('turnOrigin') == 'task_notification')
        or (entry.get('type') == 'attachment' and message.get('type') == 'queued_command'
            and message.get('commandMode') == 'task-notification'))


def is_user_role_prompt(entry):
    if entry.get('type') != 'user' or entry.get('isMeta') or is_task_notification(entry):
        return False
    message = entry.get('message')
    if not isinstance(message, dict) or message.get('role') != 'user':
        return False
    content = message.get('content')
    items = content if isinstance(content, list) else [content]
    return bool(content) and not any(isinstance(item, dict) and item.get('type') == 'tool_result'
                                     for item in items)


def _text_blocks(content):
    """Texts of a block-list prompt; None unless every block is a dict with a string type and every text block has a string text."""
    if (not isinstance(content, list) or any(not isinstance(block, dict) or not isinstance(block.get('type'), str)
            or (block['type'] == 'text' and not isinstance(block.get('text'), str)) for block in content)):
        return None
    return [block['text'] for block in content if block['type'] == 'text']


def _queued_prompt(entry):
    """Attachment that delivers a prompt while Claude works; the row has no actor markers.

    The host writes the prompt as text, or as content blocks when the user attached an image.
    """
    attachment = entry.get('attachment') if entry.get('type') == 'attachment' else None
    if (isinstance(attachment, dict) and attachment.get('type') == 'queued_command'
            and attachment.get('commandMode') == 'prompt'
            and (isinstance(attachment.get('prompt'), str) or _text_blocks(attachment.get('prompt')) is not None)
            and not entry.get('isMeta') and not entry.get('isSidechain')):
        return attachment
    return None


def is_queued_human_prompt(entry):
    """Input the user typed while Claude worked; the host stamps origin.kind=human."""
    attachment = _queued_prompt(entry)
    return (attachment is not None and not attachment.get('isMeta')
            and isinstance(attachment.get('origin'), dict) and attachment['origin'].get('kind') == 'human')


def is_prompt_row(entry):
    """Start a turn at a user-role prompt row or a queued prompt carrying the host's human-origin marker."""
    return is_user_role_prompt(entry) or is_queued_human_prompt(entry)


# Bytes before a stored position that a later read compares with the file, so a replaced
# or cut file is noticed without its device and inode.
CURSOR_TAIL_BYTES = 4096
BOUNDARY_BLOCK_BYTES = 65536


def cursor_key(path):
    """Key of a transcript file in stored positions and boundaries: its resolved path, without device or inode.

    A path whose links form a loop gets a key on every Python version; opening that path raises OSError.
    """
    return str(Path(os.path.realpath(path)))


def cursor_tail(raw):
    """Length and digest of the last bytes of raw, at most CURSOR_TAIL_BYTES of them."""
    length = min(CURSOR_TAIL_BYTES, len(raw))
    return dict(tail_length=length, tail_digest=text_digest(raw[len(raw) - length:]))


def tail_matches(tail, entry):
    """Whether tail is the bytes entry recorded; bytes that do not end a committed line never match."""
    return (len(tail) == entry['tail_length'] and (not tail or tail.endswith(b'\n'))
            and text_digest(tail) == entry['tail_digest'])


def read_appended(path, select, *, strict=False):
    """Read a transcript from the position that a stored entry allows.

    select(cursor_key) returns None, or (entry, start) for an entry that recorded a position
    and the bytes before it. The read starts at start while the file still holds those bytes
    before the position. Otherwise it starts at the first byte, or returns None when strict.
    The result holds the bytes from base, up to CURSOR_TAIL_BYTES of the bytes before base
    and the file's first line.
    """
    key = cursor_key(path)
    with io_path(key).open('rb') as stream:
        chosen, base = select(key), 0
        if chosen is not None and chosen[0]['offset'] != 0:
            entry, start = chosen
            offset, length = entry['offset'], entry['tail_length']
            usable = offset <= os.fstat(stream.fileno()).st_size and 1 <= length <= offset and 0 <= start <= offset
            if usable:
                stream.seek(offset - length)
                usable = tail_matches(stream.read(length), entry)
            if usable:
                base = start
            elif strict:
                return None
        stream.seek(0)
        first_line = stream.readline()
        before_start = max(0, base - CURSOR_TAIL_BYTES)
        stream.seek(before_start)
        before = stream.read(base - before_start)
        raw = stream.read()
    return dict(cursor_key=key, base=base, raw=raw, before=before, first_line=first_line)


def capture_append_boundary(path_value):
    """Record the last complete line's end and the bytes immediately before it."""
    if not isinstance(path_value, str) or not Path(path_value).is_absolute():
        return None
    try:
        path = cursor_key(path_value)
        with io_path(path).open('rb') as stream:
            end = os.fstat(stream.fileno()).st_size
            while end:
                start = max(0, end - BOUNDARY_BLOCK_BYTES)
                stream.seek(start)
                block = stream.read(end - start)
                if len(block) != end - start:
                    return None
                length = committed_length(block)
                if not length:
                    end = start
                    continue
                # The last LF can be near the start of this block. Read only the missing tail bytes.
                tail = block[max(0, length - CURSOR_TAIL_BYTES):length]
                missing = min(start, CURSOR_TAIL_BYTES - len(tail))
                if missing:
                    stream.seek(start - missing)
                    earlier = stream.read(missing)
                    if len(earlier) != missing:
                        return None
                    tail = earlier + tail
                return dict(path=path, offset=start + length, **cursor_tail(tail))
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return None
    return dict(path=path, offset=0, **cursor_tail(b''))


def native_input_actor(entry):
    """Require positive host origin; message wording supplies no actor evidence.

    An SDK-started turn or a queued app event is non-human context: 'sdk' for a
    user row that can serve as a content original, 'context' for an app event.
    """
    if entry.get('isSidechain'):
        return None
    if is_task_notification(entry):
        return 'notification'
    if entry.get('isMeta'):
        return None
    if is_queued_human_prompt(entry):
        return 'human'
    origin = entry.get('origin')
    if (is_user_role_prompt(entry) and isinstance(origin, dict) and origin.get('kind') == 'human'
            and entry.get('promptSource') != 'system' and entry.get('turnOrigin') in (None, 'human')):
        return 'human'
    entrypoint = entry.get('entrypoint')
    if not isinstance(entrypoint, str) or entrypoint not in SDK_ENTRYPOINTS or entry.get('userType') != 'external':
        return None
    if (is_user_role_prompt(entry) and origin is None
        and entry.get('promptSource') == 'sdk' and entry.get('turnOrigin') == 'sdk'
        and (entry.get('isMeta') is None or entry.get('isMeta') is False)
        and (entry.get('isSidechain') is None or entry.get('isSidechain') is False)):
        content = entry['message'].get('content')
        if isinstance(content, str) or (isinstance(content, list) and content and all(
            isinstance(block, dict) and block.get('type') == 'text'
            and isinstance(block.get('text'), str) and not set(block) - {'type', 'text', 'cache_control'}
            for block in content)):
            return 'sdk'
    attachment = _queued_prompt(entry)
    if attachment is not None and isinstance(attachment.get('prompt'), str) and set(attachment) <= APP_EVENT_KEYS:
        return 'context'
    return None


def _input_text(entry):
    if entry.get('type') == 'attachment':
        attachment = entry.get('attachment')
        return attachment.get('prompt') if isinstance(attachment, dict) else None
    message = entry.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    if isinstance(content, list):
        texts = [item.get('text') for item in content if isinstance(item, dict) and item.get('type') == 'text']
        return ''.join(texts) if texts and all(isinstance(text, str) for text in texts) else None
    return content if isinstance(content, str) else None


def matches_input_text(content, binding):
    """Correlate a hook prompt with a full text or one unique complete block.

    Whole plaintext envelopes retain either native concatenation or the host's
    newline-joined prompt serialization, without whitespace normalization.
    Native actor metadata authenticates the actor separately. Desktop can add
    host guidance beside the submitted prompt; this match removes no sibling
    and never treats a substring or a textual marker as origin evidence.
    """
    def exact(text):
        return matches_input(text, binding)
    if isinstance(content, str):
        return exact(content)
    texts = _text_blocks(content)
    if texts is None:
        return False
    if texts and (exact(''.join(texts)) or exact('\n'.join(texts))):
        return True
    return sum(block.get('type') == 'text' and not set(block) - {'type', 'text', 'cache_control'}
               and exact(block.get('text')) for block in content) == 1


def _row_content(entry):
    message = entry.get('message')
    return message.get('content') if isinstance(message, dict) else _input_text(entry)


def _candidate_texts(content):
    """Every text form matches_input_text can bind, so an index lookup misses no match."""
    if isinstance(content, str):
        return [content]
    texts = _text_blocks(content)
    return [''.join(texts), '\n'.join(texts), *texts] if texts else []

"""Native transcript boundaries shared by intake and completion consumers.

Dependencies: Python standard library. Core code classifies rows by the host's
delivery and origin markers, which do not prove a human sender. Unresolved
transport never becomes the current input that Core code recorded.
"""
from __future__ import annotations

import copy
import hashlib
import glob
import json
import os
from pathlib import Path

import install_destination
from hook_definitions import SUPPORTED_PLATFORMS
from source_reference import matches_input, reference_source_prefix, SourceReferenceError, text_digest
from text_lines import committed_byte_lines, committed_length, committed_lines, committed_records

# Host entrypoints whose SDK-started turns Core reads as non-human context.
SDK_ENTRYPOINTS = frozenset({'sdk-cli', 'claude-desktop'})
# Every key Claude desktop 2.1.295-2.1.299 writes on an app event delivered
# while Claude works; its prompt is text. Its marker is the missing origin, so any
# other key or prompt shape keeps the row unknown instead of removing a human
# input's authority.
APP_EVENT_KEYS = frozenset({'type', 'commandMode', 'prompt', 'source_uuid', 'timestamp', 'delivery_id'})
# Actors a located row can resolve to; None means the markers are unknown.
RESOLVED_ACTORS = ('human', 'sdk', 'context', 'notification')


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



def codex_current_turn(rows):
    """Return the latest turn_context's index and nonempty turn ID, or None when unavailable."""
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        if not isinstance(row, dict) or row.get('type') != 'turn_context':
            continue
        payload = row.get('payload')
        turn = payload.get('turn_id') if isinstance(payload, dict) else None
        return (index, turn) if isinstance(turn, str) and turn else None
    return None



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


def codex_transcript_path(platform_dir, session_id, *, model_provider=None):
    """Find one native transcript and inspect only its owning header."""
    if (not isinstance(platform_dir, str) or not Path(platform_dir).is_absolute()
            or not isinstance(session_id, str) or not session_id):
        return None
    matches = []
    for area in ('sessions', 'archived_sessions'):
        matches.extend((Path(platform_dir) / area).rglob('*-' + glob.escape(session_id) + '.jsonl'))
    if len(matches) != 1:
        return None
    path = matches[0]
    try:
        with path.open('rb') as stream:
            header = json.loads(stream.readline())
        if (codex_session_owner([header]) != session_id
                or (model_provider is not None and header['payload'].get('model_provider') != model_provider)):
            return None
    except (OSError, ValueError):
        return None
    return str(path.resolve())

def read_entries(path_value, session=None):
    if not isinstance(path_value, str) or not Path(path_value).is_absolute():
        return []
    try:
        lines = committed_lines(Path(path_value).read_text(encoding='utf-8', errors='replace')).values()
    except OSError:
        return []
    entries = []
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and (session is None or row.get('sessionId') == session):
            entries.append(row)
    return entries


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


def assistant_text_this_turn(entries):
    """Select the last Claude assistant message after the latest turn-starting prompt row."""
    start = next((i for i in range(len(entries) - 1, -1, -1)
                  if is_prompt_row(entries[i])), -1)
    for entry in reversed(entries[start + 1:]):
        message = entry.get('message')
        if not isinstance(message, dict) or message.get('role') != 'assistant':
            continue
        content = message.get('content')
        items = content if isinstance(content, list) else [content]
        return '\n'.join(item if isinstance(item, str) else item['text']
            for item in items if isinstance(item, str) or (isinstance(item, dict)
                and item.get('type') == 'text' and isinstance(item.get('text'), str)))
    return ''


def stop_response_text(hook_payload):
    """Select one native Stop body for both Core and its completion consumer.

    Inline event text outranks a transcript that can lag behind that event.
    Transcript fallback retains native session and turn boundaries.
    """
    data = hook_payload if isinstance(hook_payload, dict) else {}
    for key in ('last_assistant_message', 'lastAssistantMessage', 'prompt_response', 'promptResponse'):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    entries = read_entries(data.get('transcript_path') or data.get('transcriptPath'))
    session = data.get('session_id') or data.get('sessionId')
    if not isinstance(session, str) or not session:
        return ''
    try:
        owner = codex_session_owner(entries)
    except ValueError:
        return ''
    if owner is not None:
        turn = data.get('turn_id')
        current = codex_current_turn(entries)
        if owner != session or current is None or current[1] != turn:
            return ''
        for row in reversed(entries[current[0] + 1:]):
            body = row.get('payload', {})
            if row.get('type') != 'response_item' or not isinstance(body, dict):
                continue
            if body.get('type') == 'message' and body.get('role') == 'user':
                return ''
            if body.get('type') != 'message' or body.get('role') != 'assistant':
                continue
            metadata = body.get('internal_chat_message_metadata_passthrough', {})
            if not isinstance(metadata, dict) or metadata.get('turn_id') != turn:
                return ''
            return '\n'.join(part['text'] for part in body.get('content', [])
                if isinstance(part, dict) and part.get('type') == 'output_text'
                and isinstance(part.get('text'), str))
        return ''
    return assistant_text_this_turn([row for row in entries
        if row.get('sessionId') == session and not row.get('isSidechain')])


def native_tool_activity(platform, session_id, hook_payload, *, input_observation=None):
    """Observe calls after the turn's latest prompt row; unavailable evidence is not absence.

    This establishes native activity only. It neither judges the response's
    meaning nor substitutes for the current Core route or authenticated review.
    """
    def result(status, reason):
        return dict(status=status, reason=reason)

    data = hook_payload if isinstance(hook_payload, dict) else {}
    if (platform not in SUPPORTED_PLATFORMS or not isinstance(session_id, str) or not session_id
            or (data.get('session_id') or data.get('sessionId')) != session_id):
        return result('unavailable', 'native-owner-mismatch')
    path = data.get('transcript_path') or data.get('transcriptPath')
    if not isinstance(path, str) or not Path(path).is_absolute():
        return result('unavailable', 'native-transcript-path-missing')
    try:
        rows = list(committed_records(Path(path).read_bytes()).values())
    except (OSError, ValueError, UnicodeError):
        return result('unavailable', 'native-transcript-unreadable')
    if not rows or any(not isinstance(row, dict) for row in rows):
        return result('unavailable', 'native-transcript-invalid')
    if platform == 'codex':
        try:
            owner = codex_session_owner(rows)
        except ValueError:
            owner = None
        if owner != session_id:
            return result('unavailable', 'native-transcript-owner-mismatch')
        turn_id = data.get('turn_id')
        current = codex_current_turn(rows)
        if current is None or current[1] != turn_id:
            return result('unavailable', 'native-turn-unavailable')
        # A Codex turn can contain several messages under the user role. Core code
        # locates the latest one in the current turn by the content kind `user.text`
        # that Codex writes on a message; the ledger observation binds its content
        # to the current input that Core code recorded, independently of tool or hook message wording.
        user_text_message = None
        for index, row in enumerate(rows):
            payload = row.get('payload')
            if row.get('type') != 'response_item' or not is_codex_user_message(payload):
                continue
            metadata = payload.get('internal_chat_message_metadata_passthrough')
            if (isinstance(metadata, dict) and metadata.get('turn_id') == turn_id
                    and isinstance(metadata.get('content_item_kinds'), list)
                    and 'user.text' in metadata['content_item_kinds']):
                user_text_message = (index, payload)
        if user_text_message is None:
            return result('unavailable', 'native-user-boundary-unavailable')
        text = codex_input_text(user_text_message[1])
        if text is None:
            return result('unavailable', 'native-user-text-unavailable')
        if not matches_input(text, input_observation):
            return result('unavailable', 'native-input-observation-mismatch')
        active_turn = turn_id
        for row in rows[user_text_message[0] + 1:]:
            payload = row.get('payload')
            if not isinstance(payload, dict):
                continue
            if row.get('type') == 'turn_context':
                active_turn = payload.get('turn_id')
            if (row.get('type') != 'response_item'
                    or payload.get('type') not in {'custom_tool_call', 'function_call'}):
                continue
            metadata = payload.get('internal_chat_message_metadata_passthrough')
            event_turn = metadata.get('turn_id') if isinstance(metadata, dict) else None
            if event_turn == turn_id:
                return result('observed', 'current-input-tool-call')
            if active_turn == turn_id and event_turn is None:
                return result('unavailable', 'native-tool-turn-unavailable')
        return result('absent', 'current-input-has-no-tool-call')
    owned = [row for row in rows if row.get('sessionId') == session_id and not row.get('isSidechain')]
    for index in range(len(owned) - 1, -1, -1):
        if is_prompt_row(owned[index]):
            for row in owned[index + 1:]:
                message = row.get('message')
                if (row.get('type') != 'assistant' or not isinstance(message, dict)
                        or message.get('role') != 'assistant'):
                    continue
                content = message.get('content')
                if isinstance(content, list) and any(isinstance(item, dict)
                        and item.get('type') == 'tool_use' for item in content):
                    return result('observed', 'current-turn-tool-call')
            return result('absent', 'current-turn-has-no-tool-call')
    return result('unavailable', 'native-user-boundary-unavailable')


# Bytes before a stored position that a later read compares with the file, so a replaced
# or cut file is noticed without its device and inode.
CURSOR_TAIL_BYTES = 4096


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
    with Path(key).open('rb') as stream:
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
    """Capture an immutable prefix, not a timing guess about the pending row."""
    if not isinstance(path_value, str) or not Path(path_value).is_absolute():
        return None
    path = Path(path_value).resolve()
    try:
        with path.open('rb') as stream:
            identity = os.fstat(stream.fileno())
            content = stream.read()
    except FileNotFoundError:
        return dict(path=str(path), device=None, inode=None, offset=0,
                    prefix_digest=hashlib.sha256(b'').hexdigest())
    except OSError:
        return None
    # An incomplete final line was not committed; inspect it after its newline arrives.
    offset = committed_length(content)
    return dict(path=str(path), device=identity.st_dev, inode=identity.st_ino, offset=offset,
                prefix_digest=hashlib.sha256(content[:offset]).hexdigest())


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
    if (is_user_role_prompt(entry) and origin is None
        and entry.get('entrypoint') in SDK_ENTRYPOINTS and entry.get('userType') == 'external'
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
    if (attachment is not None and isinstance(attachment.get('prompt'), str) and set(attachment) <= APP_EVENT_KEYS
            and entry.get('entrypoint') in SDK_ENTRYPOINTS and entry.get('userType') == 'external'):
        return 'context'
    return None


def input_shape(entry):
    """Host markers of an input row for failure records; the message text never enters it."""
    def marker(value):
        if value is None or isinstance(value, bool):
            return value
        return value[:64] if isinstance(value, str) else type(value).__name__
    if not isinstance(entry, dict):
        return json.dumps(dict(type='invalid'))
    attachment = entry.get('attachment') if entry.get('type') == 'attachment' else None
    origin = (attachment if isinstance(attachment, dict) else entry).get('origin')
    shape = dict(type=marker(entry.get('type')), entrypoint=marker(entry.get('entrypoint')),
                 userType=marker(entry.get('userType')), promptSource=marker(entry.get('promptSource')),
                 turnOrigin=marker(entry.get('turnOrigin')), isMeta=bool(entry.get('isMeta')),
                 origin=marker(origin.get('kind')) if isinstance(origin, dict) else marker(origin))
    if isinstance(attachment, dict):
        shape.update(attachment=marker(attachment.get('type')), commandMode=marker(attachment.get('commandMode')),
                     keys=sorted(str(key)[:64] for key in attachment))
    return json.dumps(shape, sort_keys=True, separators=(',', ':'))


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


class TranscriptSnapshot:
    """One read of a transcript: identity, bytes, prefix digests and a text-digest index."""

    def __init__(self, identity, raw):
        self.identity, self.raw = identity, raw
        self._hashers = {0: hashlib.sha256()}
        self._index, self._indexed_from = None, None

    @classmethod
    def read(cls, path):
        try:
            with Path(path).open('rb') as stream:
                identity = os.fstat(stream.fileno())
                return cls((identity.st_dev, identity.st_ino), stream.read())
        except (OSError, TypeError, ValueError):
            return None

    def prefix_digest(self, offset):
        """Digest of raw[:offset]; queue boundaries grow, so each call hashes only new bytes."""
        if type(offset) is not int or not 0 <= offset <= len(self.raw):
            return None
        base = max(point for point in self._hashers if point <= offset)
        hasher = self._hashers[base].copy()
        hasher.update(self.raw[base:offset])
        self._hashers[offset] = hasher.copy()
        return hasher.hexdigest()

    def matches_boundary(self, boundary):
        """Whether this read retains the captured file identity and committed prefix."""
        if not isinstance(boundary, dict) or not {'device', 'inode', 'offset', 'prefix_digest'} <= boundary.keys():
            return False
        digest = self.prefix_digest(boundary['offset'])
        return (digest is not None and digest == boundary['prefix_digest']
                and (boundary['inode'] is None or self.identity == (boundary['device'], boundary['inode'])))

    def cursor_key(self, path):
        """Key used by persisted native cursors; keep the original JSON byte representation."""
        return hashlib.sha256(json.dumps([path, *self.identity]).encode()).hexdigest()

    def rows_with(self, char_count, digest, start):
        """(start, end) of committed user or attachment rows at or after start that carry the text."""
        if self._index is None or start < self._indexed_from:
            self._index, self._indexed_from = {}, start
            for row_start, end, line in committed_byte_lines(self.raw, start):
                try:
                    entry = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(entry, dict) or entry.get('type') not in ('user', 'attachment'):
                    continue
                for text in set(_candidate_texts(_row_content(entry))):
                    try:
                        row_digest = text_digest(text)
                    except UnicodeEncodeError:
                        continue  # the hook staged UTF-8 bytes, so this text equals no staged input
                    self._index.setdefault((len(text), row_digest), []).append((row_start, end))
        return [row for row in self._index.get((char_count, digest), []) if row[0] >= start]

class TranscriptCache:
    """Each transcript is read once per caller operation, such as one reconcile.

    Rows the host appends after that read wait for the caller's next operation.
    """

    def __init__(self):
        self._snapshots = {}

    def snapshot(self, path):
        if path not in self._snapshots:
            self._snapshots[path] = TranscriptSnapshot.read(path)
        return self._snapshots[path]


def locate_staged_input(observation, session_id, cursors, *, cache=None):
    """Find the one native row of a staged input, or name why no row is usable.

    status is located, row-not-found, row-ambiguous or transcript-unavailable.
    A digest correlates content within an authenticated append window; it does
    not classify content. Exact native origin supplies the actor independently.
    """
    unavailable = dict(status='transcript-unavailable')
    boundary = observation.get('transcript_boundary')
    if not isinstance(boundary, dict) or not isinstance(boundary.get('path'), str):
        return unavailable
    snapshot = (cache if cache is not None else TranscriptCache()).snapshot(boundary['path'])
    if snapshot is None:
        return unavailable
    try:
        if not snapshot.matches_boundary(boundary):
            return unavailable
        cursor_key = snapshot.cursor_key(boundary['path'])
        start = max(boundary['offset'], cursors.get(cursor_key, 0))
    except (KeyError, TypeError, ValueError):
        return unavailable
    if start > len(snapshot.raw):
        return unavailable
    matches = []
    for row_start, end in snapshot.rows_with(observation.get('input_char_count'), observation.get('input_digest'), start):
        entry = json.loads(snapshot.raw[row_start:end])
        if (entry.get('sessionId') != session_id
                or (entry.get('isMeta') and not is_task_notification(entry)) or entry.get('isSidechain')):
            continue
        # promptId belongs to a native prompt grain and may repeat. It is only
        # an additional correlation constraint, never observation identity.
        native_id = entry.get('promptId')
        if native_id is not None and native_id != observation.get('native_prompt_id'):
            continue
        if matches_input_text(_row_content(entry), observation):
            matches.append((row_start, end, entry))
    if len(matches) != 1:
        return dict(status='row-ambiguous' if matches else 'row-not-found', cursor_key=cursor_key)
    row_start, end, entry = matches[0]
    match = dict(status='located', actor=native_input_actor(entry), cursor_key=cursor_key,
                 start_offset=row_start, end_offset=end)
    if match['actor'] is None:
        match['shape'] = input_shape(entry)
    if match['actor'] == 'sdk':
        try:
            source = reference_source_prefix(boundary['path'], end, 'sha256:' + snapshot.prefix_digest(end))
        except SourceReferenceError:
            return unavailable
        match.update(native_source=source,
            native_file_identity=dict(device=snapshot.identity[0], inode=snapshot.identity[1]))
    return match


def resolve_staged_input(observation, session_id, cursors, *, allow_unknown=False, cache=None):
    """Return one native actor/row locator, or leave the transport unresolved."""
    located = locate_staged_input(observation, session_id, cursors, cache=cache)
    if located['status'] != 'located' or (located['actor'] is None and allow_unknown is not True):
        return None
    return {key: value for key, value in located.items() if key not in ('status', 'shape')}

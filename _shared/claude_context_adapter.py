"""Pure Claude native transcript and Anthropic Messages context adapter.

This module does not read credentials, choose consumed content, contact a model,
or modify originals.
"""
import copy
import hashlib
from itertools import chain
import json
from pathlib import Path
import re

import install_destination
import native_transcript
from native_transcript import (_candidate_texts, _row_content, _text_blocks, correlate_prompt_index,
                               is_task_notification, is_user_role_prompt, matches_input_text, native_input_actor)
from source_reference import io_path, json_digest, matches_input, reference_source_prefix, SourceReferenceError
from text_lines import committed_byte_lines

platform = 'claude'
# Start of the line that names an input by Ghost-ALICE's ID. The host stores the systemMessage of a
# UserPromptSubmit hook in an attachment row under the prompt's row; a message with this line names that input.
INPUT_ID_LINE_PREFIX = 'ghost-alice-input-id: '
# Text of the single block in the row the host writes when the user interrupts a turn.
INTERRUPT_TEXTS = ('[Request interrupted by user]', '[Request interrupted by user for tool use]')
# Leading tag of the rows the host writes for a built-in slash command and for its output.
LOCAL_COMMAND_TAGS = ('<command-name>', '<local-command-stdout>')
# Bytes hashed per read of the part of a transcript that a partial read did not load.
PREFIX_HASH_CHUNK_BYTES = 65536


class NativeContextRejected(ValueError):
    """The supplied native message or explicit selection is unsupported."""


class SignedPrefixSelectionUnsupported(NativeContextRejected):
    """Client substitution cannot preserve Claude's signed semantic prefix."""
    reason = 'signed-prefix-selection-unsupported'


class ToolInputSelectionUnsupported(NativeContextRejected):
    """Explicit combined input/result omission requires server-owned clearing."""
    reason = 'tool-input-selection-requires-server'


def _semantic_block(value):
    if isinstance(value, list):
        return [_semantic_block(block) for block in value]
    if not isinstance(value, dict):
        return value
    result = {key: copy.deepcopy(content) for key, content in value.items() if key != 'cache_control'}
    # cache_control inside a tool's input is a semantic argument, not metadata.
    if value.get('type') in ('message', 'tool_result') and isinstance(value.get('content'), list):
        result['content'] = _semantic_block(value['content'])
    return result


def semantic_fingerprint(block):
    return json_digest(_semantic_block(block))


def claude_home(source):
    """Claude Code's config folder as text: the Ghost-ALICE override, then CLAUDE_CONFIG_DIR, then `.claude` under the user's home."""
    return (source.get('GHOST_ALICE_CLAUDE_DIR') or source.get('CLAUDE_CONFIG_DIR')
            or str(install_destination.home_directory(source) / '.claude'))


def hook_transcript_path(hook_payload):
    """Return the absolute transcript path supplied by a Claude hook."""
    path = hook_payload.get('transcript_path') or hook_payload.get('transcriptPath')
    return path if isinstance(path, str) and Path(path).is_absolute() else None


def native_path(home, session):
    """Return the unique exact-session transcript, or None when unavailable."""
    if (not isinstance(session, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', session)
        or not isinstance(home, (str, Path)) or not str(home) or not Path(home).is_absolute()):
        raise NativeContextRejected('An absolute Claude home and exact session are required')
    projects = (Path(home) / 'projects').resolve()
    physical_root = io_path(projects, walk=True)
    matches = []
    for candidate in native_transcript.transcript_candidates(projects, session + '.jsonl'):
        physical = io_path(candidate, walk=True)
        resolved = physical.resolve()
        if physical.is_file() and resolved.is_relative_to(physical_root):
            matches.append(str(projects / resolved.relative_to(physical_root)))
    return matches[0] if len(matches) == 1 else None


def _normalize_message(role, content):
    if role not in ('user', 'assistant'):
        raise NativeContextRejected('A native user or assistant role is required')
    if role == 'user' and isinstance(content, str):
        content = [dict(type='text', text=content)]
    if (not isinstance(content, list)
        or any(not isinstance(block, dict) or not isinstance(block.get('type'), str) for block in content)):
        raise NativeContextRejected('Native content blocks are unavailable')
    return dict(type='message', role=role, content=copy.deepcopy(content))


def native_records_from_rows(rows):
    """Normalize the same immutable row snapshot the caller checked for ownership."""
    if not isinstance(rows, dict) or any(type(n) is not int or n < 1 for n in rows):
        raise NativeContextRejected('One-based native row coordinates are required')
    records = {}
    for record, row in rows.items():
        if not isinstance(row, dict):
            raise NativeContextRejected('A native JSONL object is required')
        if is_content_user_attachment(row):
            records[record] = _normalize_message('user', row['attachment']['prompt'])
            continue
        if row.get('type') not in ('user', 'assistant'):
            continue
        message = row.get('message')
        if not isinstance(message, dict) or message.get('role') != row['type']:
            raise NativeContextRejected('The native envelope and message role differ')
        records[record] = _normalize_message(message['role'], message.get('content'))
    return records


def input_messages(items):
    """Return indexed user messages without tool results; this does not identify their actors."""
    if isinstance(items, dict) and all(type(record) is int and record > 0 for record in items):
        ordered = sorted(items.items())
    elif isinstance(items, list):
        ordered = enumerate(items)
    else:
        raise NativeContextRejected('Ordered native or wire messages are required')
    prompts = []
    for index, item in ordered:
        if not isinstance(item, dict) or item.get('role') != 'user':
            continue
        content = item.get('content')
        if isinstance(content, list) and any(isinstance(block, dict) and block.get('type') == 'tool_result'
                                             for block in content):
            continue
        prompts.append((index, _normalize_message('user', content)))
    return prompts

def bound_input_index(messages, native_records, input_record, binding):
    """Correlate the caller's bound native input with wire order; wording supplies no actor."""
    from native_transcript import matches_input_text
    prompts = input_messages(native_records)
    original = next((item for record, item in prompts if record == input_record), None)
    if original is None or not matches_input_text(original['content'], binding):
        raise NativeContextRejected('Native input differs from the canonical intake receipt')
    try:
        return correlate_prompt_index(
            [(record, semantic_fingerprint(item)) for record, item in prompts],
            [(index, semantic_fingerprint(item)) for index, item in input_messages(messages)], input_record)
    except ValueError as error:
        raise NativeContextRejected(str(error)) from error

def _signed(block):
    return (isinstance(block, dict)
            and (block.get('type') in ('thinking', 'redacted_thinking', 'compaction') or 'signature' in block))


def require_rewriteable_prefix(request):
    """Reject client changes to an existing or future thinking-bound prefix.

    The host retains original messages, so even a first thinking-enabled request
    must keep that same prefix for the signed blocks generated from it. Thinking
    can be the model default: only explicit disabled thinking permits a rewrite.
    Examine content blocks only: tool arguments and producer JSON can contain unrelated
    fields named signature. The caller invokes this only for eligible changes.
    """
    thinking = request.get('thinking')
    if not isinstance(thinking, dict) or thinking.get('type') != 'disabled':
        raise SignedPrefixSelectionUnsupported(SignedPrefixSelectionUnsupported.reason)
    contents = [message.get('content') for message in request['messages']
                if isinstance(message, dict)]
    contents.append(request.get('system'))
    if any(isinstance(content, list) and any(_signed(block) for block in content)
           for content in contents):
        raise SignedPrefixSelectionUnsupported(SignedPrefixSelectionUnsupported.reason)


def selected_value(item, choice):
    """Return only the explicitly supported native text or tool-result value."""
    if not isinstance(choice, dict) or choice.get('kind') not in ('message', 'assistant', 'output'):
        raise NativeContextRejected('The explicit Claude context kind is unsupported')
    index = choice.get('block_index')
    if (not isinstance(item, dict) or item.get('type') != 'message'
        or item.get('role') not in ('user', 'assistant') or not isinstance(item.get('content'), list)
        or type(index) is not int or not 0 <= index < len(item['content'])):
        raise NativeContextRejected('The selected native block is unavailable')
    block = item['content'][index]
    kind = choice['kind']
    if not isinstance(block, dict) or _signed(block):
        raise NativeContextRejected('Signed or unknown native blocks cannot be selected')
    if kind in ('message', 'assistant'):
        if (kind == 'assistant' and item['role'] != 'assistant') or block.get('type') != 'text':
            raise NativeContextRejected('The selected native text role or block type is unsupported')
        if isinstance(block.get('text'), str):
            return block
    elif item['role'] == 'user' and block.get('type') == 'tool_result':
        value = block.get('content')
        if isinstance(value, str):
            return value
        if (isinstance(value, list) and all(isinstance(part, dict) and isinstance(part.get('type'), str)
                                          and not _signed(part) for part in value)):
            return value
    raise NativeContextRejected('The selected native text or tool-result content is unsupported')


def _blocks(messages):
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get('role') not in ('user', 'assistant'):
            continue
        content = message.get('content')
        if isinstance(content, str):
            yield index, 0, message['role'], dict(type='text', text=content), True
        elif isinstance(content, list):
            for block_index, block in enumerate(content):
                if isinstance(block, dict):
                    yield index, block_index, message['role'], block, False


def _native_blocks(originals):
    for record, item in sorted(originals.items()):
        for _, block_index, role, block, _ in _blocks([item]):
            yield record, block_index, role, block


def _call_fingerprint(block):
    # Claude native responses record the direct caller; host replay omits this
    # default. Compare that exact transport difference only, without changing
    # source fingerprints, tool arguments, non-direct callers or signed history.
    if block.get('type') == 'tool_use' and block.get('caller') == {'type': 'direct'}:
        block = {key: value for key, value in block.items() if key != 'caller'}
    return semantic_fingerprint(block)


def _paired(originals, wire_blocks, record, index, target):
    from response_context_use import _Native
    identifier = target[3].get('tool_use_id')
    if not isinstance(identifier, str) or not identifier:
        return False
    pair = _Native.from_records(originals, 'claude').pair(identifier)
    if pair is None or pair[1][:2] != (record, index):
        return False
    wire_calls = [block for block in wire_blocks if block[2] == 'assistant'
                  and block[3].get('type') == 'tool_use' and block[3].get('id') == identifier]
    wire_results = [block for block in wire_blocks if block[2] == 'user'
                    and block[3].get('type') == 'tool_result' and block[3].get('tool_use_id') == identifier]
    return (len(wire_calls) == len(wire_results) == 1
            and wire_results[0][:2] == target[:2]
            and wire_calls[0][:2] < target[:2]
            and _call_fingerprint(pair[0][3]) == _call_fingerprint(wire_calls[0][3]))

def _validate_choice(choice):
    if not isinstance(choice, dict) or choice.get('kind') not in ('message', 'assistant', 'output'):
        raise NativeContextRejected('The explicit Claude context kind is unsupported')
    disposition = choice.get('disposition', 'replace')
    if disposition not in ('keep', 'replace', 'omit'):
        raise NativeContextRejected('A keep, replace or omit disposition is required')
    if 'clear_tool_inputs' in choice and (type(choice['clear_tool_inputs']) is not bool
        or choice['kind'] != 'output' or (choice['clear_tool_inputs'] and disposition != 'omit')):
        raise NativeContextRejected('Combined tool input/result scope requires an explicit output omit')
    if choice.get('clear_tool_inputs') is True and (
        type(choice.get('call_record')) is not int or choice['call_record'] < 1
        or type(choice.get('call_block_index')) is not int or choice['call_block_index'] < 0
        or not isinstance(choice.get('call_digest'), str) or not choice['call_digest']):
        raise NativeContextRejected('An authenticated original call binding is required')
    if (type(choice.get('record')) is not int or choice['record'] < 1
        or type(choice.get('block_index')) is not int or choice['block_index'] < 0
        or any(not isinstance(choice.get(key), str) or not choice[key].strip()
               for key in ('summary', 'next_need', 'item_digest', 'block_digest',
                           'source_locator'))
        or (disposition == 'replace' and (not isinstance(choice.get('replacement_text'), str)
                                         or not choice['replacement_text'].strip()))):
        raise NativeContextRejected('Explicit native coordinates, identities and replacement text are required')


def request_apply(request, originals, selections, *, _inspect=None, input_index=None):
    """Apply authenticated explicit choices to uniquely matched wire blocks.

    Stale source identities preserve the complete request. A missing, ambiguous,
    or unpaired wire block is left intact. Unsupported selections are rejected.
    Eligible client changes to a thinking-capable or signed prefix are rejected
    before any mutation or selection observation.
    """
    if (not isinstance(request, dict) or not isinstance(request.get('messages'), list)
        or not isinstance(originals, dict) or any(type(record) is not int or record < 1 for record in originals)
        or not isinstance(selections, list)):
        raise NativeContextRejected('Native records, explicit selections and Anthropic messages are required')
    result = copy.deepcopy(request)
    for choice in selections:
        _validate_choice(choice)
    wire_blocks = list(_blocks(request['messages']))
    changes, positions = [], set()
    latest_user_role_prompt_index = (input_index if input_index is not None else
        max((index for index, _ in input_messages(request['messages'])), default=-1))
    for choice in selections:
        record, index = choice['record'], choice['block_index']
        original = originals.get(record)
        if original is None or json_digest(original) != choice['item_digest']:
            return result, []
        value = selected_value(original, choice)
        if json_digest(value) != choice['block_digest']:
            return result, []
        block = original['content'][index]
        matches = [target for target in wire_blocks if target[2] == original['role']
                   and semantic_fingerprint(target[3]) == semantic_fingerprint(block)]
        if len(matches) != 1:
            continue
        target = matches[0]
        if choice['kind'] == 'output' and not _paired(originals, wire_blocks, record, index, target):
            continue
        if choice.get('clear_tool_inputs') is True:
            call_item = originals.get(choice['call_record'])
            call_blocks = call_item.get('content') if isinstance(call_item, dict) else None
            call_index = choice['call_block_index']
            if (not isinstance(call_blocks, list) or call_index >= len(call_blocks)
                or call_item.get('role') != 'assistant' or not isinstance(call_blocks[call_index], dict)
                or call_blocks[call_index].get('type') != 'tool_use'
                or call_blocks[call_index].get('id') != target[3].get('tool_use_id')
                or json_digest(call_blocks[call_index]) != choice['call_digest']):
                return result, []
        if target[:2] in positions:
            return result, []
        positions.add(target[:2])
        if choice.get('disposition') == 'omit':
            if choice['kind'] != 'output':
                wire_message = request['messages'][target[0]]
                if (target[0] == latest_user_role_prompt_index or set(target[3]) - {'type', 'text', 'cache_control'}
                    or set(wire_message) - {'role', 'content', 'type'}):
                    continue
            elif isinstance(value, list) and any(part.get('type') != 'text'
                or set(part) - {'type', 'text', 'cache_control'} for part in value):
                continue
        changes.append((choice, target))
    if _inspect is not None:
        _inspect.extend(dict(choice, message_index=target[0], wire_block_index=target[1])
                        for choice, target in changes)
        return result, []
    changes = [(choice, target) for choice, target in changes if choice.get('disposition', 'replace') != 'keep']
    if any(choice.get('clear_tool_inputs') is True for choice, _ in changes):
        raise ToolInputSelectionUnsupported(ToolInputSelectionUnsupported.reason)
    if changes:
        require_rewriteable_prefix(request)
    observations, removed_blocks, removed_messages = [], {}, set()
    for choice, target in changes:
        message_index, block_index, _, before, string_content = target
        after = copy.deepcopy(before)
        field = 'content' if choice['kind'] == 'output' else 'text'
        disposition = choice.get('disposition', 'replace')
        replacement = '' if disposition == 'omit' else choice['replacement_text']
        after[field] = replacement
        if disposition == 'omit' and choice['kind'] != 'output':
            if string_content:
                removed_messages.add(message_index)
            else:
                removed_blocks.setdefault(message_index, set()).add(block_index)
        elif string_content:
            result['messages'][message_index]['content'] = replacement
        else:
            result['messages'][message_index]['content'][block_index] = after
        forwarded_value = after['content'] if choice['kind'] == 'output' else after
        observations.append(dict(record=choice['record'], block_index=choice['block_index'], kind=choice['kind'],
                                 disposition=disposition,
                                 source_locator=choice['source_locator'],
                                 original=f"{choice['source_locator']}#record={choice['record']},content={choice['block_index']}",
                                 message_index=message_index, wire_block_index=block_index,
                                 original_item_digest=choice['item_digest'], original_block_digest=choice['block_digest'],
                                 forwarded_block_digest=json_digest(forwarded_value),
                                 original_semantic_block_digest=semantic_fingerprint(before),
                                 forwarded_semantic_block_digest=semantic_fingerprint(after)))
    for index, indices in removed_blocks.items():
        content = result['messages'][index]['content']
        result['messages'][index]['content'] = [block for n, block in enumerate(content) if n not in indices]
        if not result['messages'][index]['content']:
            removed_messages.add(index)
    for observation in observations:
        index, block_index = observation['message_index'], observation['wire_block_index']
        deleted = index in removed_messages or block_index in removed_blocks.get(index, ())
        if deleted:
            observation['forwarded_block_digest'] = None
            observation['forwarded_semantic_block_digest'] = None
        observation['forwarded_message_index'] = None if index in removed_messages else index - sum(
            n < index for n in removed_messages)
        observation['forwarded_wire_block_index'] = None if deleted else block_index - sum(
            n < block_index for n in removed_blocks.get(index, ()))
    result['messages'] = [message for n, message in enumerate(result['messages']) if n not in removed_messages]
    return result, observations


def _replacement_carrier(choice, blocks, calls, results):
    """Check Core's authenticated publication against the actual wire carrier.

    Core verifies native ownership, originals and executed publication before
    enriching the choice. This pure check neither creates that provenance nor
    rewrites the signed prefix; it confirms the needed context is in this input.
    """
    context = choice.get('replacement_context')
    if not isinstance(context, dict) or set(context) != {'projection', 'carrier'}:
        return None
    projection, carrier = context['projection'], context['carrier']
    if (not isinstance(projection, dict)
        or set(projection) != {'schema_version', 'context_reference', 'replacements'}
        or projection['schema_version'] != 'context-replacement-output.v1'
        or not isinstance(projection['context_reference'], str)
        or not re.fullmatch(r'sha256:[0-9a-f]{64}', projection['context_reference'])
        or projection['context_reference'] != choice.get('reference')
        or not isinstance(projection['replacements'], list) or not projection['replacements']
        or not isinstance(carrier, dict)
        or set(carrier) != {'message_index', 'wire_block_index', 'tool_use_id'}
        or any(type(carrier[key]) is not int or carrier[key] < 0
               for key in ('message_index', 'wire_block_index'))
        or not isinstance(carrier['tool_use_id'], str) or not carrier['tool_use_id']
        or choice.get('clear_tool_inputs', False) is not False):
        return None
    coordinates = set()
    for replacement in projection['replacements']:
        if (not isinstance(replacement, dict)
            or set(replacement) != {'record', 'block_index', 'summary', 'next_need', 'original'}
            or type(replacement['record']) is not int or replacement['record'] < 1
            or type(replacement['block_index']) is not int or replacement['block_index'] < 0
            or any(not isinstance(replacement[key], str) or not replacement[key].strip()
                   for key in ('summary', 'next_need', 'original'))):
            return None
        coordinate = (replacement['record'], replacement['block_index'])
        if coordinate in coordinates:
            return None
        coordinates.add(coordinate)
    if (type(choice.get('record')) is not int or type(choice.get('block_index')) is not int
        or not isinstance(choice.get('source_locator'), str)):
        return None
    expected = dict(record=choice['record'], block_index=choice['block_index'],
                    summary=choice.get('summary'), next_need=choice.get('next_need'),
                    original=f"{choice['source_locator']}#record={choice['record']},content={choice['block_index']}")
    if expected not in projection['replacements']:
        return None
    identifier = carrier['tool_use_id']
    position = (carrier['message_index'], carrier['wire_block_index'])
    selected_position = (choice.get('message_index'), choice.get('wire_block_index'))
    if (identifier not in calls or results.get(identifier) != position
        or any(type(index) is not int or index < 0 for index in selected_position)
        or calls[identifier][1:] <= selected_position):
        return None
    matches = [block for message_index, block_index, role, block, _ in blocks
               if (message_index, block_index) == position and role == 'user'
               and block.get('type') == 'tool_result' and block.get('tool_use_id') == identifier]
    if len(matches) != 1 or 'signature' in matches[0]:
        return None
    from response_context_use import _output
    digest = json_digest({key: value for key, value in projection.items() if key != 'context_reference'})
    _, count, occurrences = _output(matches[0].get('content'), 'claude',
        projection['context_reference'], digest, {}, marker='context_reference')
    return copy.deepcopy(carrier) if count == occurrences == 1 else None


def _recent_pair_scope(blocks, calls, results, omitted, originals, prospective_carrier):
    """Map an authenticated selected prefix to a conservative retained suffix."""
    if set(calls) != set(results):
        return None, 0, [], 'server-context-pair-unverified'
    order = sorted(calls, key=lambda identifier: calls[identifier][1:])
    if order != sorted(results, key=results.get):
        return None, 0, [], 'server-context-order-unverified'
    native_call_blocks, native_result_blocks = {}, {}
    wire_call_blocks, wire_result_blocks = {}, {}
    for source_blocks, call_index, result_index in (
        (_native_blocks(originals),native_call_blocks,native_result_blocks),
        (blocks,wire_call_blocks,wire_result_blocks)):
        for value in source_blocks:
            role, block = value[2:4]
            if role=='assistant' and block.get('type')=='tool_use':
                identifier, index = block.get('id'), call_index
            elif role=='user' and block.get('type')=='tool_result':
                identifier, index = block.get('tool_use_id'), result_index
            else:
                continue
            if isinstance(identifier,str):
                index.setdefault(identifier,[]).append(value)
    native_calls, native_results = {}, {}
    for identifier in order:
        nc, nr = native_call_blocks.get(identifier,[]), native_result_blocks.get(identifier,[])
        wc, wr = wire_call_blocks.get(identifier,[]), wire_result_blocks.get(identifier,[])
        if len(nc)!=1 or len(wc)!=1 or len(wr)!=1 or _call_fingerprint(nc[0][3])!=_call_fingerprint(wc[0][3]):
            return None, 0, [], 'server-context-pair-unverified'
        native_calls[identifier] = nc[0][:2]
        if not nr and identifier==prospective_carrier and identifier==order[-1]:
            # Readiness already authenticates this exact Core-issued capsule.
            # Its missing native result can only contribute retained suffix
            # count in a dry inspection, never completed carrier authority.
            continue
        if (len(nr)!=1 or nc[0][:2]>=nr[0][:2]
            or semantic_fingerprint(nr[0][3])!=semantic_fingerprint(wr[0][3])):
            return None, 0, [], 'server-context-pair-unverified'
        native_results[identifier] = nr[0][:2]
    if (order != sorted(native_calls,key=native_calls.get)
        or [identifier for identifier in order if identifier in native_results] != sorted(native_results,key=native_results.get)
        or (prospective_carrier in native_calls and prospective_carrier not in native_results
            and any(position>=native_calls[prospective_carrier] for position in native_results.values()))):
        return None, 0, [], 'server-context-order-unverified'
    names = {calls[identifier][0] for identifier in omitted}
    # An older unselected result of an included name cannot be protected by
    # keeping only recent pairs. Later holes instead start the retained suffix.
    names = {name for name in names if next(identifier for identifier in order
             if calls[identifier][0]==name) in omitted}
    holes = [results[identifier] for identifier in order if calls[identifier][0] in names and identifier not in omitted]
    cutoff = min(holes) if holes else None
    eligible = {identifier for identifier in omitted if calls[identifier][0] in names
                and (cutoff is None or results[identifier]<cutoff)}
    keep = sum(position>=cutoff for position in results.values()) if cutoff is not None else 0
    included = {calls[identifier][0] for identifier in eligible}
    excluded = sorted({call[0] for call in calls.values()} - included)
    named_order = [identifier for identifier in order if calls[identifier][0] in included]
    guaranteed = set(named_order[:max(0,len(named_order)-keep)])
    prefix = set()
    for identifier in order:
        if identifier not in omitted:
            break
        prefix.add(identifier)
    # Empty exclusions make retention count unambiguous. Preserve every target
    # the named policy already guarantees under the more-retaining filtered
    # count; otherwise the global prefix would strand independent selections.
    if prefix and guaranteed <= prefix and (prefix != guaranteed or eligible != guaranteed):
        return prefix, len(order)-len(prefix), [], None
    return eligible, keep, excluded, None


def server_context_omit(request, selections, *, originals=None, _inspect_only=False, _prospective_carrier=None):
    """Request server clearing for authenticated, exactly representable results.

    An explicit replace also needs Core's exact native publication carrier;
    the replacement context must already appear in the unmodified wire input.
    Core supplies inspected whole-block choices. The provider clears by tool
    name and a recent-pair retention window, not arbitrary result ID. Every
    included result before that window must have an authenticated disposition.
    A retained suffix requires full native/wire pairs and matching chronology.
    The signed client history stays unchanged. Observations describe requested
    policy, never server adoption or guaranteed clearing of each original.
    """
    preserve = lambda reason: (request, [], reason)
    if _prospective_carrier is not None and not _inspect_only:
        return preserve('server-context-pair-unverified')
    if not isinstance(request, dict) or not isinstance(request.get('messages'), list):
        return preserve('input-unclassified')
    blocks = list(_blocks(request['messages']))
    if any(block.get('type') == 'compaction' or (str(block.get('type')).endswith('tool_result')
            and block.get('type') != 'tool_result') for _, _, _, block, _ in blocks):
        return preserve('server-context-structure-unsupported')
    policy = request.get('context_management', {})
    if (not isinstance(policy, dict) or set(policy) - {'edits'}
        or not isinstance(policy.get('edits', []), list)
        or any(not isinstance(edit, dict) or edit.get('type') != 'clear_thinking_20251015'
               for edit in policy.get('edits', []))):
        return preserve('server-context-policy-unsupported')
    calls, results = {}, {}
    for message_index, block_index, role, block, _ in blocks:
        kind = block.get('type')
        if kind == 'tool_use':
            identifier, name = block.get('id'), block.get('name')
            if (role != 'assistant' or not isinstance(identifier, str) or not identifier
                or identifier in calls or not isinstance(name, str) or not name):
                return preserve('server-context-pair-unverified')
            calls[identifier] = (name, message_index, block_index)
        elif kind == 'tool_result':
            identifier = block.get('tool_use_id')
            if role != 'user' or not isinstance(identifier, str) or not identifier or identifier in results:
                return preserve('server-context-pair-unverified')
            results[identifier] = (message_index, block_index)
        elif kind == 'server_tool_use':
            return preserve('server-context-structure-unsupported')
    if any(identifier not in calls or calls[identifier][1:] >= position
           for identifier, position in results.items()):
        return preserve('server-context-pair-unverified')
    selected, replacement_carriers = {}, {}
    for choice in selections:
        if choice.get('kind') != 'output':
            continue
        position = (choice['message_index'], choice['wire_block_index'])
        if choice.get('disposition') == 'omit':
            selected[position] = choice
        elif choice.get('disposition') == 'replace':
            carrier = _replacement_carrier(choice, blocks, calls, results)
            if carrier is not None:
                selected[position] = choice
                replacement_carriers[position] = carrier
    # The native summary is the replacement's needed input. Even another
    # current omit declaration cannot clear its carrier while it is consumed.
    protected_carriers = {carrier['tool_use_id'] for carrier in replacement_carriers.values()}
    selected = {position: choice for position, choice in selected.items()
                if not any(results.get(identifier) == position for identifier in protected_carriers)}
    omitted = {identifier for identifier, position in results.items() if position in selected}
    if not omitted:
        return preserve('server-context-selection-unrepresentable')
    protected_names = {name for identifier, (name, _, _) in calls.items() if identifier not in omitted}
    eligible = {identifier for identifier in omitted if calls[identifier][0] not in protected_names}
    keep = 0
    excluded = sorted({name for name, _, _ in calls.values()} - {calls[identifier][0] for identifier in eligible})
    if eligible != omitted and originals is not None:
        eligible, keep, excluded, reason = _recent_pair_scope(blocks,calls,results,omitted,originals,_prospective_carrier)
        if reason:
            return preserve(reason)
    if not eligible:
        return preserve('server-context-name-scope-unrepresentable')
    input_scopes = {selected[results[identifier]].get('clear_tool_inputs', False) for identifier in eligible}
    if len(input_scopes) != 1:
        return preserve('server-context-input-scope-unrepresentable')
    clear_inputs = input_scopes == {True}
    edit = dict(type='clear_tool_uses_20250919', trigger={'type': 'input_tokens', 'value': 1},
                keep={'type': 'tool_uses', 'value': keep}, clear_tool_inputs=clear_inputs, exclude_tools=excluded)
    result = copy.deepcopy(request)
    result['context_management'] = copy.deepcopy(policy)
    result['context_management'].setdefault('edits', []).append(edit)
    observations = [dict(selected[results[identifier]], tool_use_id=identifier,
                         provider_application='requested', application='server-context-management',
                         server_edit=copy.deepcopy(edit)) for identifier in results if identifier in eligible]
    for observation in observations:
        position = results[observation['tool_use_id']]
        if position in replacement_carriers:
            observation['replacement_carrier'] = replacement_carriers[position]
    reason = ('server-context-replace-requested' if any(observation.get('disposition') == 'replace'
              for observation in observations) else 'server-context-omit-requested')
    return request if _inspect_only else result, observations, reason


def input_id_line(input_event_id):
    """The line that names an input by Ghost-ALICE's ID in the systemMessage of a UserPromptSubmit hook."""
    return f'{INPUT_ID_LINE_PREFIX}{input_event_id}'


def has_input_id_line(entry, input_event_id=None):
    """Whether the prompt hook names this input, or any input when checking a legacy candidate."""
    attachment = entry.get('attachment') if entry.get('type') == 'attachment' else None
    if not (isinstance(attachment, dict) and attachment.get('type') == 'hook_system_message'
            and attachment.get('hookEvent') == 'UserPromptSubmit' and isinstance(attachment.get('content'), str)):
        return False
    lines = attachment['content'].splitlines()
    if input_event_id is None:
        return any(line.startswith(INPUT_ID_LINE_PREFIX) and line[len(INPUT_ID_LINE_PREFIX):].strip() for line in lines)
    return input_id_line(input_event_id) in lines


def owns_row(row, session_id):
    """Whether the row belongs to the session's main chain."""
    return row.get('sessionId') == session_id and not row.get('isSidechain')


def prompt_id_matches(entry, observation):
    """Whether the row has no host prompt ID or the one the hook observed; the ID can repeat, so it only narrows."""
    return entry.get('promptId') in (None, observation.get('native_prompt_id'))


def prompt_texts(entry):
    """Every text form of a user or attachment row that a staged input's text can equal."""
    return _candidate_texts(_row_content(entry)) if entry.get('type') in ('user', 'attachment') else []


def row_link_key(entry):
    """The row's uuid, by which an answer's parentUuid chain reaches the row; None without a non-empty one."""
    value = entry.get('uuid')
    return value if isinstance(value, str) and value else None


def is_transcript_only(entry):
    """Whether the host marked the row as shown in the transcript only, as it marks a compaction summary."""
    return entry.get('isVisibleInTranscriptOnly') is True


def is_queued_user_row(entry):
    """Whether the row is a user-role prompt the host took from its queue."""
    return is_user_role_prompt(entry) and entry.get('promptSource') == 'queued'


def is_content_user_attachment(row):
    """Whether the row delivers a prompt as a queued_command attachment outside a sidechain.

    The prompt is text or a block list. The mode, the origin and the meta marker are not read.
    """
    attachment = row.get('attachment') if row.get('type') == 'attachment' else None
    return (isinstance(attachment, dict) and attachment.get('type') == 'queued_command'
            and not row.get('isSidechain')
            and (isinstance(attachment.get('prompt'), str) or _text_blocks(attachment.get('prompt')) is not None))


def _user_content(entry):
    message = entry.get('message')
    return message.get('content') if isinstance(message, dict) else None


def is_local_command_row(entry):
    """Whether the host wrote the row for a built-in slash command or for its output.

    The host runs no prompt hook for such a row and starts no turn at it. The row has no
    promptSource key and its content is text that starts with one of LOCAL_COMMAND_TAGS;
    a prompt the user typed with the same text has the key.
    """
    content = _user_content(entry)
    return (entry.get('type') == 'user' and 'promptSource' not in entry and isinstance(content, str)
            and content.startswith(LOCAL_COMMAND_TAGS))


def is_interrupt_row(entry):
    """Whether the host wrote the row when the user interrupted a turn.

    The host runs no prompt hook for the row. The row has no promptSource key and its content
    is one text block with one of INTERRUPT_TEXTS; a prompt the user typed with the same text has the key.
    """
    content = _user_content(entry)
    return (entry.get('type') == 'user' and 'promptSource' not in entry and isinstance(content, list)
            and len(content) == 1 and isinstance(content[0], dict) and content[0].get('type') == 'text'
            and content[0].get('text') in INTERRUPT_TEXTS)


def is_input_row(entry):
    """Whether an input can have the row as its own row; the sender is not read.

    A queued_command attachment with a prompt is an input row whatever its meta marker. A user
    row is one when it is a prompt or a task notification, except a meta row that is no task
    notification and a local command row.
    """
    return is_content_user_attachment(entry) or (
        (not entry.get('isMeta') or is_task_notification(entry))
        and (is_user_role_prompt(entry) or (entry.get('type') == 'user' and is_task_notification(entry)))
        and not is_local_command_row(entry))


def can_bind_input(entry):
    """Whether a prompt-shaped row can belong to an input after excluding summaries and interruptions."""
    return is_input_row(entry) and not is_transcript_only(entry) and not is_interrupt_row(entry)


def _boundary_start(boundary):
    """First byte a read needs to check the boundary: the bytes its tail digest covers, or the whole prefix."""
    return boundary['offset'] - boundary['tail_length'] if 'tail_digest' in boundary else 0


class TranscriptSnapshot:
    """One read of a transcript from byte base: its bytes, prefix digests and row indexes.

    Row positions and digest offsets are positions in the file, whatever base is.
    """

    def __init__(self, raw, *, base=0, path=None):
        self.raw, self.base, self.path = raw, base, path
        self._hashers = {0: hashlib.sha256()}
        self._index, self._indexed_from = None, None
        self._uuid_rows = {}

    @classmethod
    def read(cls, path, boundary=None):
        """Read the transcript once, from the first byte a check of boundary needs.

        A boundary with tail_digest and a position after the first byte is read from the first
        byte its digest covers; any other boundary is read from the first byte of the file.
        None is a settled result: the path names no file or cannot be a path, the file does not
        hold the bytes that such a boundary recorded before its position (the file is cut before
        the position or holds other bytes there), or the boundary's fields cannot be compared.
        Any other OSError is a transient failure and reaches the caller.
        """
        try:
            partial = boundary is not None and 'tail_digest' in boundary
            appended = native_transcript.read_appended(
                path, lambda key: (boundary, _boundary_start(boundary)) if partial else None, strict=partial)
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            return None
        return None if appended is None else cls(appended['raw'], base=appended['base'], path=appended['cursor_key'])

    def prefix_digest(self, offset):
        """SHA-256 hex digest of the file's first offset bytes, or None when this read cannot vouch for them.

        A read from the first byte hashes its own bytes; boundaries grow, so each call hashes
        only new bytes. A partial read hashes the file before base and accepts the bytes from
        base only while they equal the bytes it holds. A missing file gives None; any other
        OSError reaches the caller.
        """
        if type(offset) is not int or not self.base <= offset <= self.base + len(self.raw):
            return None
        if self.base == 0:
            point = max(point for point in self._hashers if point <= offset)
            hasher = self._hashers[point].copy()
            hasher.update(self.raw[point:offset])
            self._hashers[offset] = hasher.copy()
            return hasher.hexdigest()
        if not isinstance(self.path, str):
            return None
        hasher, remaining = hashlib.sha256(), self.base
        try:
            with io_path(self.path).open('rb') as stream:
                while remaining:
                    chunk = stream.read(min(PREFIX_HASH_CHUNK_BYTES, remaining))
                    if not chunk:
                        return None
                    hasher.update(chunk)
                    remaining -= len(chunk)
                held = stream.read(offset - self.base)
        except FileNotFoundError:
            return None
        if held != self.raw[:offset - self.base]:
            return None
        hasher.update(held)
        return hasher.hexdigest()

    def matches_boundary(self, boundary):
        """Whether this read still holds what the boundary captured before its position.

        A file read must have the same resolved path at capture, read and lookup.
        A boundary with tail_digest compares the bytes right before the position, so a file
        replaced with other bytes there or cut before the position does not match; a position
        after the first byte compares at least one byte. A boundary with prefix_digest compares
        the whole prefix and needs a read from the first byte.
        """
        if not isinstance(boundary, dict) or type(boundary.get('offset')) is not int:
            return False
        if self.path is not None and (boundary.get('path') != self.path or self.cursor_key(self.path) != self.path):
            return False
        offset = boundary['offset']
        if 'tail_digest' in boundary:
            length = boundary.get('tail_length')
            if (type(length) is not int or (offset != 0 and length < 1)
                    or not (self.base <= offset - length and offset <= self.base + len(self.raw))):
                return False
            return native_transcript.tail_matches(self.raw[offset - length - self.base:offset - self.base], boundary)
        if 'prefix_digest' not in boundary or self.base != 0:
            return False
        digest = self.prefix_digest(offset)
        return digest is not None and digest == boundary['prefix_digest']

    def cursor_key(self, path):
        """Key under which stored positions name the transcript file."""
        return native_transcript.cursor_key(path)

    def rows_with(self, char_count, digest, start):
        """(start, end) file positions of committed user or attachment rows at or after start that carry the text."""
        if self._index is None or start < self._indexed_from:
            self._index, self._indexed_from = {}, start
            for row_start, end, line in committed_byte_lines(self.raw, start - self.base):
                try:
                    entry = json.loads(line)
                except (ValueError, UnicodeError, RecursionError):
                    continue
                if not isinstance(entry, dict):
                    continue
                for text in set(prompt_texts(entry)):
                    try:
                        row_digest = native_transcript.text_digest(text)
                    except UnicodeEncodeError:
                        continue  # the hook staged UTF-8 bytes, so this text equals no staged input
                    self._index.setdefault((len(text), row_digest), []).append((row_start + self.base, end + self.base))
        return [row for row in self._index.get((char_count, digest), []) if row[0] >= start]

    def _index_uuid_rows(self, start):
        """Keep unique rows separate from the alternatives behind a repeated key."""
        if start not in self._uuid_rows:
            rows, duplicates = {}, {}
            for row_start, end, line in committed_byte_lines(self.raw, start - self.base):
                try:
                    entry = json.loads(line)
                except (ValueError, UnicodeError, RecursionError):
                    continue
                key = row_link_key(entry) if isinstance(entry, dict) else None
                if key is None:
                    continue
                row = row_start + self.base, end + self.base, entry
                if key in rows:
                    duplicates[key] = [rows.pop(key), row]
                elif key in duplicates:
                    duplicates[key].append(row)
                else:
                    rows[key] = row
            self._uuid_rows[start] = rows, duplicates
        return self._uuid_rows[start]

    def rows_by_uuid(self, start):
        """Only a unique UUID identifies a parent in an input ID chain."""
        return self._index_uuid_rows(start)[0]

    def duplicate_rows_by_uuid(self, start):
        """For legacy exclusion, preserve every possible parent even when its UUID is ambiguous."""
        return self._index_uuid_rows(start)[1]


class TranscriptCache:
    """Reads each transcript once per caller operation while that read covers the boundaries asked for.

    Rows the host appends after a read wait for the caller's next operation.
    """

    def __init__(self):
        self._snapshots = {}

    def snapshot(self, path, boundary):
        """The kept read when it starts at or before the bytes the boundary compares; otherwise a new read.

        A new read starts earlier than the kept one, so it also covers the boundaries the kept
        one covered. None and a raised OSError are not kept: the next boundary reads the file again.
        """
        kept = self._snapshots.get(path)
        if kept is not None:
            try:
                if kept.base <= _boundary_start(boundary):
                    return kept
            except (KeyError, TypeError):
                pass
        snapshot = TranscriptSnapshot.read(path, boundary)
        if snapshot is not None:
            self._snapshots[path] = snapshot
        return snapshot


def _prompts_named_by_hooks(rows, session_id, input_event_id, prompt_shaped, *, duplicates):
    """Trace each matching hook to its first prompt. For legacy exclusion follow every possible branch.

    A new input needs a chain of unique keys. A legacy input cannot take a prompt that *might* belong
    to any ID line, even if a repeated key stops that line from proving ownership.
    """
    candidates = chain(rows.values(), chain.from_iterable(duplicates.values()))
    parents = [entry.get('parentUuid') for _, _, entry in candidates
               if owns_row(entry, session_id) and has_input_id_line(entry, input_event_id)]
    reached, seen = {}, set()
    while parents:
        key = parents.pop()
        if not isinstance(key, str) or key in seen:
            continue
        seen.add(key)
        alternatives = (rows[key],) if key in rows else duplicates.get(key, ())
        for row in alternatives:
            if prompt_shaped(row[2]):
                reached[key] = row
            else:
                parents.append(row[2].get('parentUuid'))
    return reached


def locate_staged_input(observation, session_id, cursors, *, cache=None, taken=None):
    """Find the one transcript row of a staged input, or name why no row is usable.

    status is located, row-not-found, row-ambiguous, transcript-unavailable or
    transcript-read-failed. An input staged with input_event_id is located through the rows
    that carry its input ID line: each row's parentUuid chain leads to the first prompt-shaped
    row. An input staged without one uses the host's promptId among prompts no ID line names. Equal text alone
    locates no row. taken holds the link key and the (cursor key, start offset) of each row that
    already belongs to another input; a row without a uuid is known by its position alone.
    """
    unavailable = dict(status='transcript-unavailable')
    boundary = observation.get('transcript_boundary')
    if not isinstance(boundary, dict) or not isinstance(boundary.get('path'), str):
        return unavailable
    try:
        snapshot = (cache if cache is not None else TranscriptCache()).snapshot(boundary['path'], boundary)
    except OSError:
        return dict(status='transcript-read-failed')
    if snapshot is None:
        return unavailable
    try:
        if not snapshot.matches_boundary(boundary):
            return unavailable
        cursor_key = snapshot.path
        start = max(boundary['offset'], cursors.get(cursor_key, 0))
    except (KeyError, TypeError, ValueError):
        return unavailable
    if start > snapshot.base + len(snapshot.raw):
        return unavailable

    def prompt_shaped(entry):
        return owns_row(entry, session_id) and is_input_row(entry) and not is_transcript_only(entry)

    def usable(row_start, entry):
        return (prompt_shaped(entry) and not is_interrupt_row(entry)
                and matches_input_text(_row_content(entry), observation)
                and (taken is None or taken.isdisjoint({row_link_key(entry), (cursor_key, row_start)})))

    input_event_id = observation.get('input_event_id')
    rows = snapshot.rows_by_uuid(start)
    duplicates = snapshot.duplicate_rows_by_uuid(start) if input_event_id is None else {}
    reached = _prompts_named_by_hooks(rows, session_id, input_event_id, prompt_shaped, duplicates=duplicates)
    if input_event_id is not None:
        candidates = [row for row in reached.values() if usable(row[0], row[2])]
    else:
        candidates = []
        for row_start, end in snapshot.rows_with(observation.get('input_char_count'), observation.get('input_digest'), start):
            entry = json.loads(snapshot.raw[row_start - snapshot.base:end - snapshot.base])
            # promptId belongs to a native prompt grain and may repeat, so it narrows the
            # rows with the staged text and never identifies an input on its own.
            key = row_link_key(entry)
            if ((key is None or key in rows) and key not in reached and entry.get('promptId') is not None
                    and prompt_id_matches(entry, observation)
                    and usable(row_start, entry)):
                candidates.append((row_start, end, entry))
    if len(candidates) != 1:
        return dict(status='row-ambiguous' if candidates else 'row-not-found', cursor_key=cursor_key)
    row_start, end, entry = candidates[0]
    match = dict(status='located', actor=native_input_actor(entry), cursor_key=cursor_key,
                 start_offset=row_start, end_offset=end, link_key=row_link_key(entry),
                 input_text=next((text for text in prompt_texts(entry) if matches_input(text, observation)), None))
    if match['actor'] == 'sdk':
        try:
            digest = snapshot.prefix_digest(end)
        except OSError:
            return dict(status='transcript-read-failed')
        if digest is None:
            return unavailable
        try:
            match['native_source'] = reference_source_prefix(boundary['path'], end, 'sha256:' + digest)
        except SourceReferenceError:
            return unavailable
    return match


def resolve_staged_input(observation, session_id, cursors, *, allow_unknown=False, cache=None):
    """Return one native actor and row locator, or None while the row is unresolved or its actor is unknown."""
    located = locate_staged_input(observation, session_id, cursors, cache=cache)
    if located['status'] != 'located' or (located['actor'] is None and allow_unknown is not True):
        return None
    return {key: value for key, value in located.items() if key not in ('status', 'input_text')}

#!/usr/bin/env python3
"""Build one structured Stop result and derive the human notice from that result."""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Mapping

import atomic_write
from codex_transcript_adapter import hook_link_key
from completion_check_validator import (extract_claim_evidence_entries, extract_control_block,
                                        extract_partial_unverified_entries, find_control_block_positions)
import ledger_access
from native_completion import assess_stop
from session_identity import session_candidates

SCHEMA_VERSION = 'stop-notice.v1'
ENV_FILE = 'GHOST_ALICE_STOP_NOTICE_FILE'
CLAIM_LIMIT = 160
CODE = re.compile(r'([a-z]+(?:-[a-z]+)+):')
# The validator's diagnostic is written for the response model, so the text names only the problem;
# the message keeps the diagnostic in issues[].detail.
ISSUE_LABELS = {
    'completion-format': 'the completion block is missing or malformed',
    'assessment-required': 'no recorded review covers the claims in the completion block',
    'assessment-invalid': 'the recorded review is not valid for {subject}',
    'assessment-unavailable': 'Core code could not look up a recorded review for {subject}',
    'route-unavailable': 'no current response route is registered for {subject}',
    'route-invalid': 'Core code could not validate the response route for {subject}',
    'route-stale': 'the registered selection cannot be used for {subject}',
    'response-assessment-required': 'no recorded review matches {subject}',
    'review-selection-unavailable': 'the recorded review cannot be applied to the current selection',
    'response-unbound': 'the recorded review is not bound to {subject}',
    'criterion-unbound': 'a reviewed claim is not bound to a criterion the current route selects',
    'response-unsupported': 'the recorded review does not support this answer',
}
# An explanation whose input has a recorded review of another answer text reports route-unavailable or
# response-assessment-required with this phrase in its detail.
OTHER_TEXT_REVIEW = 'binds this input but not this exact answer'
# Why a declared row is on hold, for each issue the route records against the row's original source.
HELD_ROW_LABELS = {
    'source-unverified': 'its original source could not be verified',
    'source-owner-unbound': 'its original source is not bound to this session',
    'source-changed': 'its original source changed',
    'source-unavailable': 'its original source could not be read',
}


def native_session(hook_payload) -> str:
    """Use only the session ID the host supplied with this event."""
    return next((value for value in session_candidates(None, hook_payload)
                 if isinstance(value, str) and value.strip()), '')


def _supplied_answer(hook_payload) -> str | None:
    """Keep the exact text the host supplied, including significant whitespace."""
    for key in ('last_assistant_message', 'lastAssistantMessage', 'prompt_response', 'promptResponse'):
        value = hook_payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def build_stop_notice(platform: str, hook_payload: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    """Build this Stop's message from the recorded review and the declared remaining work."""
    session = native_session(hook_payload)
    source = ledger_access.source_environment(platform, session, environment=env)
    assessment = assess_stop(source, text=_supplied_answer(hook_payload), turn_id=hook_link_key(hook_payload))
    return notice_from_assessment(assessment)


def notice_from_assessment(assessment):
    """Render the input, answer check and declared work from one assessment."""
    text = assessment['validation_text']
    control = _control(text) if assessment['body_digest'] is not None else None
    block = extract_control_block(text, control) if control else ''
    current = assessment['completion_route']['route_binding'] == 'current'
    route = assessment['response_route'] or {}
    message = dict(schema_version=SCHEMA_VERSION, platform=assessment['platform'], session_id=assessment['session_id'],
                   input_event_id=assessment['input_event_id'], comparison_scope=assessment['comparison_scope'],
                   context_status=assessment['context_status'], body_digest=assessment['body_digest'], control=control,
                   registration_sequence=route.get('registration_sequence') if current else None,
                   response_reference=assessment['response_reference'], remaining_work=_remaining_work(assessment),
                   claims=None, unsupported_claims=[], issues=[], unresolved_criteria=[], state='quiet', text='')
    if message['comparison_scope'] == 'input':
        message['earlier_input'] = assessment['earlier_input']
    judgments = assessment.get('claim_judgments')
    if judgments is not None:
        # One claim can name several criteria and so carry several recorded verdicts; count claims, not verdicts.
        entries = extract_claim_evidence_entries(block) if block else []
        claims: dict[int, list[str]] = {}
        for judgment in judgments:
            failed = claims.setdefault(judgment['claim_index'], [])
            if judgment['verdict'] != 'supported':
                failed.append(judgment['criterion_id'])
        message['claims'] = dict(reviewed=len(claims), supported=sum(not failed for failed in claims.values()))
        message['unsupported_claims'] = [dict(criteria=failed, claim=_claim(entries, index))
                                         for index, failed in sorted(claims.items()) if failed]
    if assessment['body_issue']:
        code = CODE.match(assessment['body_issue'])
        message['issues'] = [dict(code=code.group(1) if code else 'completion-format',
                                  repair_target=assessment['repair_target'], detail=assessment['body_issue'])]
    if control == 'partial-check':
        message['unresolved_criteria'] = [dict(criterion=criterion, reason=reason)
                                          for criterion, reason in extract_partial_unverified_entries(block)]
    if (message['unsupported_claims'] or message['issues'] or message['unresolved_criteria']
            or message['remaining_work'].get('items')):
        message.update(state='notice', text=render(message))
    return message


def record_notice(message, path, env):
    """Export a completed observation to a path explicitly supplied by a standalone caller."""
    path = Path(path)
    try:
        recorded = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        recorded = None
    if recorded == message:
        return message
    try:
        atomic_write.write_bytes(path, json.dumps(message, ensure_ascii=False, indent=2).encode('utf-8'), env=env)
    except (OSError, ValueError) as error:
        return dict(message, file_error=f'{type(error).__name__}: {error}')
    return message


def render(message: Mapping[str, Any]) -> str:
    """Write the notice text: English labels, and the claims and reasons as the response model wrote them."""
    unsupported, unresolved = message['unsupported_claims'], message['unresolved_criteria']
    issues = [issue for issue in message['issues'] if issue['code'] != 'assessment-unsupported']
    work = message['remaining_work']
    items, stopped = work.get('items') or [], work.get('control') in {'model-reported-human-stop', 'human-stop'}
    input_only = message.get('comparison_scope') == 'input'
    summary = []
    if unsupported:
        reviewed = (message['claims'] or {}).get('reviewed', len(unsupported))
        summary.append(f'the recorded review does not support {len(unsupported)} of {reviewed} claims')
    if issues:
        summary.append(_count(len(issues), 'issue') + (' found' if input_only else ' found while checking this answer'))
    if unresolved:
        summary.append('partial completion with ' + _count(len(unresolved), 'unresolved criterion', 'unresolved criteria'))
    if items:
        summary.append(_count(len(items), 'remaining work item', 'remaining work items') + ' the response model declared' + (", the response model reports the human user's stop instruction" if stopped else ''))
    scope = ''
    if input_only:
        target = 'an earlier input' if message['earlier_input'] else 'the input'
        scope = f'Records for {target} the response model selected (turn unconfirmed). '
    lines = [f'Ghost-ALICE Stop notice: {scope}' + '; '.join(summary) + '.']
    lines += [f"- Not supported ({_criteria(claim['criteria'])}): {claim['claim']}" for claim in unsupported]
    lines += [f'- Issue: {_issue_label(issue, input_only=input_only)}' for issue in issues]
    lines += [f"- Unresolved ({_criteria([entry['criterion']])}): {entry['reason']}" for entry in unresolved]
    label = "Remaining work the response model declared, the response model reports the human user's stop instruction" if stopped else 'Remaining work the response model declared'
    for item in items:
        # Continuation lines keep a row's reason, its next needed information and its state apart.
        lines += [f"- {label} ({_criteria(item['criteria'])}): {item['reason']}",
                  f"  Next needed information: {item['next_information']}"]
        if not stopped and item['prerequisite'] == 'missing':
            lines.append('  Prerequisite: not available yet')
        if item.get('source_issue'):
            lines.append('  On hold: ' + HELD_ROW_LABELS.get(item['source_issue'], item['source_issue']))
    if work.get('declared') and not items:
        lines.append('- The response model declared that no follow-up is needed in a later call.')
    return '\n'.join(lines)


def _control(text: str) -> str | None:
    found = [(offset, name) for name in ('completion-check', 'partial-check')
             for offset in find_control_block_positions(text, name)]
    return min(found)[1] if found else None


def _claim(entries: list[dict[str, Any]], index: int) -> str:
    claim = str(entries[index].get('claim', '')) if 0 <= index < len(entries) else ''
    return claim if len(claim) <= CLAIM_LIMIT else claim[:CLAIM_LIMIT].rstrip() + '…'


def _remaining_work(assessment: Mapping[str, Any]) -> dict[str, Any]:
    """Only the rows the response model declared in the current route; a selected criterion alone is not one."""
    route = assessment.get('response_route')
    binding = (assessment.get('completion_route') or {}).get('route_binding')
    if binding != 'current':
        return dict(declared=False, route_binding=binding or 'missing')
    if not route or route.get('status') != 'ready':
        return dict(declared=False, route_binding='invalid')
    from response_route import declared_work_view
    feedback, issues = declared_work_view(route)
    if not feedback:
        return {'declared': False}
    items = []
    for index, row in enumerate(feedback['items']):
        item = dict(criteria=[ref['criterion_id'] for ref in row['criterion_refs']], reason=row['reason'],
                    next_information=row['next_information'], prerequisite=row['prerequisite'])
        if issue := issues.get(f'/declared_remaining_work/items/{index}'):
            item['source_issue'] = issue
        items.append(item)
    return dict(declared=True, control=feedback['control'], items=items)


def _issue_label(issue: Mapping[str, Any], *, input_only: bool) -> str:
    if issue['code'] == 'review-criterion-withdrawn':
        return issue['detail'].removeprefix('review-criterion-withdrawn: ')
    if OTHER_TEXT_REVIEW in str(issue['detail']):
        if input_only:
            return 'the supplied text differs from the reviewed draft for this input'
        return "the response model's recorded response review covers this input but not this exact answer"
    if input_only and issue['code'] == 'response-unsupported':
        return 'the recorded review does not confirm support for the matching draft'
    subject = 'the supplied text' if input_only else 'this answer'
    label = ISSUE_LABELS.get(issue['code'])
    return label.format(subject=subject) if label else f"Core code could not check {subject} ({issue['code']})"


def _criteria(ids: list[str]) -> str:
    return ('criterion ' if len(ids) == 1 else 'criteria ') + ', '.join(ids)


def _count(number: int, singular: str, plural: str | None = None) -> str:
    return f'{number} {singular if number == 1 else (plural or singular + "s")}'

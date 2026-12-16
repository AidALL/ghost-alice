"""Core-owned native assessment service behind the Stop script.

Callers supply native coordinates and the observed body, never policy inputs,
claim validity, selected work or evidence verdicts. This request/result boundary
does not depend on the host ordering its independently registered Stop hooks.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import sqlite3

from completion_check_validator import looks_like_evidence_claim, validate_completion_text
from completion_route import select_completion_route
import ledger_access


@dataclass(frozen=True)
class _AnswerCheck:
    issue: str | None
    repair_target: str | None
    claim_judgments: list | None = None
    response_reference: str | None = None


def _check_registered_review(root, owner, connection, text, selection, *, completion):
    from completion_assessment import CompletionAssessmentError, ResponseReviewNotRecorded, recorded_answer_review
    target = 'completion_metadata' if completion else 'response_review'
    try:
        review = recorded_answer_review(root, owner, connection, selection, text, completion=completion)
    except ResponseReviewNotRecorded:
        return None
    except CompletionAssessmentError as exc:
        return _AnswerCheck(f'{exc.reason}: {exc}', target, response_reference=exc.response_reference)
    issue = None
    if review.verdict != 'supported':
        issue = 'response-unsupported: The recorded review does not confirm support for the matching draft.'
    elif completion and any(j['verdict'] != 'supported' for j in review.claims):
        issue = 'assessment-unsupported: The recorded claim review does not support every asserted claim.'
    return _AnswerCheck(issue, target, review.claims if completion else None, review.response_reference)


def _assess_answer(root, owner, connection, selection, binding, text, marker, encoding_issue, *, compare_draft=False):
    if text is None:
        return _AnswerCheck(None, None)
    if encoding_issue:
        return _AnswerCheck(encoding_issue, 'response_review')
    event = selection.state.get('canonical_input_event_id') if selection else None
    route = selection.route if selection else None
    same_input = route and event and route['input_event_id'] == event
    check = None
    if compare_draft and event and text.strip() and (not marker or (same_input and binding == 'stale')):
        check = _check_registered_review(root, owner, connection, text, selection, completion=marker)
        if check is not None and check.issue:
            return check
    if marker and binding != 'current':
        if binding == 'invalid':
            return _AnswerCheck('route-invalid: Core could not validate the response route for this answer.',
                                'response_route')
        if same_input and binding == 'stale':
            return _AnswerCheck('route-stale: The registered selection cannot be used for this answer. Register the current selection.',
                    'response_route')
        return _AnswerCheck('route-unavailable: The response model must use task-router to register the current '
                'response-route with Core code before submitting evidence. Retain existing proof; '
                'a missing route does not invalidate the business result.', 'response_route')
    issue = validate_completion_text(text)
    if issue:
        return _AnswerCheck(issue, 'completion_metadata')
    if compare_draft and marker:
        check = _check_registered_review(root, owner, connection, text, selection, completion=True)
    return check or _AnswerCheck(None, 'completion_metadata')


def assess_stop(source, *, text: str | None, turn_id: str | None):
    """Check the host observation. A turn names an input, never a reviewed draft."""
    def matches_input(event):
        return turn_id == event.get('link_key')

    return _assess(source, text, None, matches_input=matches_input, turn_id=turn_id)


def assess_native_completion(source, *, text='', transaction=None):
    """Compare a supplied draft with legacy review records, without attributing a delivery."""
    if not isinstance(text, str):
        raise ValueError('Invalid native assessment request')
    return _assess(source, text, transaction)


def _assess(source, text, transaction, *, matches_input=None, turn_id=None):
    body_digest = encoding_issue = None
    if text is not None:
        try:
            body_digest = 'sha256:' + hashlib.sha256(text.encode('utf-8')).hexdigest()
        except UnicodeEncodeError:
            encoding_issue = (
                'response-unbound: Core could not encode the observed answer as UTF-8. '
                'No digest or recorded review was accepted for this answer.'
            )
    source = dict(source)
    platform, session = source.get('GHOST_ALICE_PLATFORM'), source.get('GHOST_ALICE_SESSION_ID')
    selection, event, route = None, None, None
    context_status, context_issue = 'unavailable', None
    marker = text is not None and looks_like_evidence_claim(text)
    selected = select_completion_route({})
    try:
        ledger, root, owner = ledger_access.coordinates(source)
        with ledger._read_connection(root, transaction) as connection:
            if connection is not None:
                try:
                    selection = ledger.read_response_selection(
                        root=root, **owner, transaction=connection, include_contract=False, matches_input=matches_input)
                    state = selection.state
                    event = state.get('canonical_input_event_id') or None
                    route = selection.route
                    if matches_input is not None and not event:
                        context_issue = 'The Stop turn could not be bound to the answered input.'
                except ValueError as exc:
                    # A damaged route does not erase its independently recorded input.
                    context_issue = str(exc)
                    state = ledger._session_header(connection, platform, session, fields=ledger.INTAKE_CONTEXT_FIELDS)
                    if state is not None:
                        answered = ledger.recorded_answered_input(connection, state, matches_input=matches_input)
                        if answered:
                            event = answered
                            state['canonical_input_event_id'] = event
                            selection = ledger.ResponseSelection(state, None, None)
            selected = select_completion_route(dict(**owner, input_event_id=event, response_route=route))
            context_status = 'available' if context_issue is None else 'unavailable'
            if context_issue is not None and marker and not encoding_issue:
                # No route was recovered. The lookup failure is independent of that binding.
                check = _AnswerCheck('assessment-unavailable: Core could not read the selection for this answer.',
                                     'response_route')
            else:
                check = _assess_answer(root, owner, connection, selection,
                    selected['route_binding'], text, marker, encoding_issue, compare_draft=matches_input is None)
    except (ValueError, OSError, ImportError, AttributeError, TypeError, sqlite3.Error) as exc:
        context_issue = str(exc)
        if context_status == 'available':
            check = _AnswerCheck(f'assessment-unavailable: {exc}', 'response_review')
        else:
            check = _assess_answer(None, None, None, None,
                'missing', text, marker, encoding_issue)
    scope = None
    earlier_input = False
    if matches_input is not None:
        if event and turn_id:
            scope = 'turn'
        elif event and event == selection.state['latest_input_event_id']:
            scope = 'input'
        elif event:
            # With no turn identity, a newer intake makes the selected input ambiguous.
            event, route, selected = None, None, select_completion_route({})
            context_status, context_issue = 'unavailable', 'Cannot attribute this Stop to the selected input.'
            issue = 'assessment-unavailable: ' + context_issue if marker else None
            check = _AnswerCheck(issue, 'response_route')
    # Preserve the model's interpretation in the same snapshot as the selected work.
    intent = None
    if scope and selected['route_binding'] == 'current':
        intent = {k: selection.state[k] for k in ledger.REPLY_INTENT_FIELDS if k in selection.state}
    return dict(schema_version='native-completion.v1', platform=platform, session_id=session,
        intent_at_delivery=intent,
        comparison_scope=scope, earlier_input=earlier_input,
        input_event_id=event, body_digest=body_digest,
        context_status=context_status, context_issue=context_issue,
        response_route=route, completion_route=selected, body_issue=check.issue,
        repair_target=check.repair_target, claim_judgments=check.claim_judgments,
        response_reference=check.response_reference,
        validation_text=text, has_evidence_marker=marker)

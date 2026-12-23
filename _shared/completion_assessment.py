"""Core code authentication of the response model's claim and response reviews.

This module checks provenance and exact bindings. It does not rerun business
observations.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import NamedTuple
import re
import sqlite3
import sys

from completion_check_validator import (extract_original_proof, parse_original_completion_evidence,
                                        looks_like_evidence_claim, review_comparison_text, validate_completion_text)
import ledger_access
from source_reference import canonical_json, json_digest, text_digest
from timestamps import parse_timestamp
from response_route import DECLARATION_KEYS, route_comparison_view, selection_view, RouteSchemaError

_SEAL = object()
_DEFINITION = ('work_unit_id', 'contract_revision', 'id', 'summary', 'source', 'selectable')
_SOURCE_RESPONSE_KIND = 'source-response-review.v2'
_REPLY_KIND = 'delivered-reply.v1'


def _contract_view(contract):
    """Compare authenticated proof contracts across the selection-flag rename."""
    try:
        return dict(contract, criteria=[selection_view(row) for row in contract['criteria']])
    except RouteSchemaError as error:
        raise CompletionAssessmentError('assessment-invalid', str(error)) from error


class CompletionAssessmentError(ValueError):
    def __init__(self, reason, detail, *, response_reference=None, source_issues=None):
        super().__init__(detail)
        self.reason = reason
        self.response_reference = response_reference
        self.source_issues = source_issues or {}


class UnsupportedProofResponse(CompletionAssessmentError):
    """Keep the claim judgments bound to the rejected whole answer."""

    def __init__(self, assessment):
        super().__init__('response-unsupported', 'The recorded response review does not support this complete response',
                         response_reference=assessment.response_reference, source_issues=assessment.source_issues)
        self.assessment = assessment


class ResponseReviewNotRecorded(CompletionAssessmentError):
    """No whole-answer review was recorded for the current explanation's input."""

    def __init__(self):
        super().__init__('response-assessment-required', 'No response review is recorded for this input')


def _require(condition, reason, detail):
    if not condition:
        raise CompletionAssessmentError(reason, detail)


class VerifiedAssessment:
    """Read-only in-process result minted only after a Core database lookup."""
    __slots__ = ('_json', '_seal', '_issues', '_candidate_json', '_response_reference')

    def __init__(self, payload, seal, source_issues=None, *, candidate=None, response_reference=None):
        _require(seal is _SEAL, 'assessment-invalid', 'A claim review read from the database is required')
        self._json, self._seal = canonical_json(payload), seal
        self._candidate_json = canonical_json(candidate if candidate is not None else payload['candidate'])
        self._issues = tuple((source_issues or {}).items())
        self._response_reference = response_reference

    @property
    def response_reference(self):
        """The whole-answer review checked with these claims, when one was identified."""
        return self._response_reference

    @property
    def candidate(self):
        return json.loads(self._candidate_json)

    @property
    def candidate_reference(self):
        return json.loads(self._json)['candidate_reference']

    @property
    def judgments(self):
        return json.loads(self._json)['judgments']

    @property
    def reference(self):
        return text_digest(self._json)

    @property
    def source_issues(self):
        return dict(self._issues)


def _coordinates(source):
    try:
        return ledger_access.coordinates(source)
    except ledger_access.CoordinateError as exc:
        raise CompletionAssessmentError(exc.reason, str(exc)) from None


def _schema(connection):
    for table in ('core_completion_candidates', 'core_completion_assessments', 'core_completion_responses'):
        connection.execute(f'''CREATE TABLE IF NOT EXISTS {table} (
            reference TEXT PRIMARY KEY, lookup_key TEXT NOT NULL, payload_json TEXT NOT NULL)''')
        for operation in ('UPDATE', 'DELETE'):
            connection.execute(f'''CREATE TRIGGER IF NOT EXISTS {table}_{operation.lower()}
                BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT, 'immutable review record'); END''')

    connection.execute('''CREATE INDEX IF NOT EXISTS completion_input ON core_completion_candidates(
        coalesce(json_extract(payload_json, '$.input_event_id'), json_extract(payload_json, '$.route.input_event_id')),
        json_extract(payload_json, '$.intent_root'))''')
    connection.execute('''CREATE INDEX IF NOT EXISTS response_candidate ON core_completion_responses(
        json_extract(payload_json, '$.candidate_reference'))''')
    connection.execute('CREATE INDEX IF NOT EXISTS reviews_by_reply ON core_completion_responses(lookup_key)')


def _stored(connection, table, reference):
    _require(connection is not None and connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone(),
        'assessment-required', 'The response model must review the original proof and record its judgments through completion_assessment.py')
    row = connection.execute(f'SELECT payload_json FROM {table} WHERE reference=?', (reference,)).fetchone()
    _require(row is not None, 'assessment-required', 'Referenced review record is unavailable')
    return _authenticated_record(reference, row[0])


def _authenticated_record(reference, payload_json):
    value = json.loads(payload_json)
    _require(json_digest(value) == reference, 'assessment-invalid', 'Stored review bytes do not match their reference')
    return value


def _current_response_context(core, root, owner, connection):
    """Read the declared selection for a new review, leaving historical lookups independent."""
    state, route = core.read_response_context(root=root, **owner, transaction=connection)
    _require_current_route(state, route)
    _require_review_declaration(route)
    return state, route


def _require_review_declaration(route):
    _require(any(key in route for key in DECLARATION_KEYS), 'remaining-work-required',
             'Before recording a new review, register declared_remaining_work for this input and selection. '
             'List required follow-up after this invocation. Use empty items only if none is needed.')


def _review_input_event(candidate):
    if candidate.get('kind') == _SOURCE_RESPONSE_KIND:
        return candidate['route']['input_event_id']
    return candidate['input_event_id']


def _require_declaration_for_current_selection(core, root, owner, connection, candidate):
    """The model may have revised the follow-up decision since preparing the draft.

    Only the candidate's own current selection can require that decision. A
    different route cannot supply it or invalidate a historical observation.
    """
    state, route = core.read_response_context(root=root, **owner, transaction=connection)
    if (route and route['status'] == 'ready' and route['input_event_id'] == _review_input_event(candidate)
            and _same_review_selection(candidate, _response_review_context(route), state)):
        _require_review_declaration(route)


def _require_current_route(state, route):
    _require(not state.get('pending_audit_event') and isinstance(route, dict) and route.get('status') == 'ready'
        and state.get('canonical_input_event_id') == route['input_event_id'],
        'route-unavailable', 'Current owned route is required')


def _relevant_context(state):
    return {k: state.get(k, {} if k == 'latest_scope' else [])
            for k in ('constraints', 'non_goals', 'decisions', 'latest_scope')}


def _current_contract(core, root, owner, connection, work_unit_id=None):
    state, route = _current_response_context(core, root, owner, connection)
    return _selected_contract(state, route, owner, work_unit_id)


def _selected_contract(state, route, owner, work_unit_id):
    units = [u for u in route['work_units'] if u['work_unit_id'] in route['selected_work_unit_ids']
             and (work_unit_id is None or u['work_unit_id'] == work_unit_id)]
    _require(len(units) == 1 and units[0]['owner'] == owner, 'criterion-unbound', 'Select exactly one owned work unit')
    unit = units[0]
    selected_ids = {r['criterion_id'] for r in route['selected_criteria'] if r['work_unit_id'] == unit['work_unit_id']}
    rows = []
    for criterion in state['acceptance_criteria']:
        if ((criterion.get('work_unit_id'), criterion.get('contract_revision'))
                != (unit['work_unit_id'], unit['contract_revision']) or criterion['id'] not in selected_ids):
            continue
        criterion_view = selection_view(criterion)
        rows.append({key: criterion_view[key] for key in _DEFINITION})
    # The response model records decisions; only each optional source records who decided, and Core does not require it.
    contract = dict(work_unit_id=unit['work_unit_id'], contract_revision=unit['contract_revision'], owner=owner,
        criteria=rows, relevant_context=_relevant_context(state))
    return contract, route['input_event_id'], route['selected_criteria']


def _lookup_key(contract, proof, verified_at):
    return json_digest(dict(contract=contract, proof_digest=text_digest(proof), verified_at=verified_at))


class _StoredClaimReview(NamedTuple):
    reference: str
    assessment: dict
    candidate: dict


def _claim_reviews(rows):
    """Authenticate both sides of the assessment-to-candidate join before comparing contracts."""
    for reference, assessment_json, candidate_json in rows:
        assessment = _authenticated_record(reference, assessment_json)
        candidate = _authenticated_record(assessment['candidate_reference'], candidate_json)
        yield _StoredClaimReview(reference, assessment, candidate)


def _matching_assessments(connection, root, owner, contract, proof, verified_at):
    """Authenticate historical payloads before comparing the supported flag aliases."""
    rows = connection.execute('''SELECT a.reference, a.payload_json, c.payload_json
        FROM core_completion_assessments a
        JOIN core_completion_candidates c ON c.reference=json_extract(a.payload_json, '$.candidate_reference')
        WHERE json_extract(c.payload_json, '$.intent_root')=?
        AND json_extract(c.payload_json, '$.contract.owner.platform')=?
        AND json_extract(c.payload_json, '$.contract.owner.session_id')=?
        AND json_extract(c.payload_json, '$.contract.work_unit_id')=?
        AND json_extract(c.payload_json, '$.proof_digest')=?
        AND json_extract(c.payload_json, '$.verified_at')=?''',
        (str(root), owner['platform'], owner['session_id'], contract['work_unit_id'],
         text_digest(proof), verified_at))
    matches = []
    for record in _claim_reviews(rows):
        payload, candidate = record.assessment, record.candidate
        _require('candidate' not in payload or payload['candidate'] == candidate,
                 'assessment-invalid', 'Embedded candidate differs from its authenticated reference')
        if (candidate['proof'] == proof and candidate['verified_at'] == verified_at
                and _contract_view(candidate['contract']) == _contract_view(contract)):
            matches.append(record)
    return matches


def _binding_comparison(binding):
    view = dict(binding, criterion=selection_view(binding['criterion']))
    view.pop('binding_id', None)
    return view


def _source_issues(candidate, source_ids=None, *, storage_root):
    from source_reference import FORMAT, CORE_FORMAT, verify_source
    issues = {}
    for source in candidate['sources']:
        if source_ids is not None and source['source_id'] not in source_ids:
            continue
        reference = source.get('storage') in (FORMAT, CORE_FORMAT)
        try:
            if reference:
                verify_source(source, storage_root=storage_root)
            elif text_digest(Path(source['locator']).read_bytes()) != source['digest']:
                issues[source['source_id']] = 'source-changed'
        except OSError:
            issues[source['source_id']] = 'source-unavailable'
        except ValueError:
            issues[source['source_id']] = 'source-changed'
    return issues


def _require_record_sources(candidate, judgments, *, storage_root):
    """A new supported judgment needs its original bytes; existing records remain historical facts."""
    from source_reference import FORMAT, CORE_FORMAT
    selected = {sid for judgment in judgments if judgment.get('verdict') == 'supported'
                for sid in judgment['source_ids']}
    references = dict(candidate, sources=[s for s in candidate['sources'] if s.get('storage') in (FORMAT, CORE_FORMAT)])
    issues = _source_issues(references, selected, storage_root=storage_root)
    _require(not issues, next(iter(issues.values()), 'source-unavailable'),
             'Original bytes for a new supported judgment are unavailable or changed')


def _reference_sources(source_paths):
    from source_reference import reference_source
    _require(isinstance(source_paths, list) and len(source_paths) == len(set(source_paths))
        and all(isinstance(p, str) and Path(p).is_absolute() for p in source_paths),
        'source-unavailable', 'Unique explicit absolute source paths are required')
    return [reference_source(path) for path in source_paths]


def response_input_binding(source, expected_input_event_id=None, *, transaction=None, recorded=None):
    """Authenticate an original native intake without promoting it to current input.

    A caller that authenticates several inputs passes recorded, the result of one
    session_intent_ledger._recorded_inputs call on the same connection; otherwise this function looks up the input.
    """
    core, root, owner = _coordinates(source)
    with core._read_connection(root, transaction) as connection:
        _require(connection is not None, 'input-unavailable', 'Original intake is unavailable')
        _require(isinstance(expected_input_event_id, str) and bool(expected_input_event_id),
            'input-unavailable', 'An exact original input event is required')
        state = core._session_header(connection, **owner, fields=core.INTAKE_CONTEXT_FIELDS)
        _require(state is not None, 'input-unavailable', 'Original owner is unavailable')
        if recorded is None:
            observations = core._recorded_observations(connection, state, {expected_input_event_id})
            value = observations.get(expected_input_event_id)
        else:
            # Batch readers include the reception order before the observation.
            entry = recorded.get(expected_input_event_id)
            value = entry[1:] if entry else None
        _require(value is not None, 'input-unavailable',
            "The ledger database does not prove that Core code recorded this original intake in the owner's session")
    digest, count, _ = value
    binding = dict(owner, input_event_id=expected_input_event_id, input_digest=digest, input_char_count=count)
    return binding


def _record_source_references(sources, root, owner, candidate_reference):
    from source_reference import core_source_reference
    return [core_source_reference(item, root, owner, candidate_reference) for item in sources]


def _same_sources(left, right):
    # Source IDs authenticate the original bytes and locator, independently of storage location.
    return [{k: s[k] for k in ('source_id', 'locator', 'digest')} for s in left] == [
        {k: s[k] for k in ('source_id', 'locator', 'digest')} for s in right]


def _response_review_key(root, owner, route, text):
    return json_digest(dict(kind=_SOURCE_RESPONSE_KIND, intent_root=str(root),
        owner=owner, route=route, text=text))


def _response_review_context(route):
    """Bind review to its task, not later planning or proof-recording labels.

    The full original route remains immutable in the candidate. Current route
    validation still checks the selection flags the response model or Core wrote, ownership and the recorded input before
    this projection is compared; the optional reason does not change answer bytes.
    """
    try:
        route = route_comparison_view(route)
    except RouteSchemaError as error:
        raise CompletionAssessmentError('response-unbound', str(error)) from error
    selected = set(route['selected_work_unit_ids'])
    return dict(
        **{key: route.get(key) for key in ('schema_version', 'platform', 'session_id',
            'input_event_id', 'boundary_ref')},
        routing_surface={key: route['routing_surface'][key]
            for key in ('response_mode', 'boundary_contract')},
        work_units=sorted((unit for unit in route['work_units']
            if unit['work_unit_id'] in selected), key=lambda unit: unit['work_unit_id']),
        selected_work_unit_ids=sorted(selected),
        selected_criteria=sorted(({key: row[key] for key in _DEFINITION}
            for row in route['selected_criteria']),
            key=lambda row: (row['work_unit_id'], row['contract_revision'], row['id'])))


def _input_review_candidates(connection, root, owner, event, *, compared_refs=()):
    """Limit draft attribution to the same ledger, owner and answered input."""
    # Unary + drops the TEXT affinity so SQLite can use the JSON expression index on both sides.
    query = '''SELECT r.reference, c.reference, c.payload_json FROM core_completion_responses r
        JOIN core_completion_candidates c ON +c.reference=json_extract(r.payload_json, '$.candidate_reference')
        WHERE json_extract(c.payload_json, '$.intent_root')=?
        AND coalesce(json_extract(c.payload_json, '$.input_event_id'),
                     json_extract(c.payload_json, '$.route.input_event_id'))=?
        AND coalesce(json_extract(c.payload_json, '$.owner.platform'),
                     json_extract(c.payload_json, '$.contract.owner.platform'))=?
        AND coalesce(json_extract(c.payload_json, '$.owner.session_id'),
                     json_extract(c.payload_json, '$.contract.owner.session_id'))=?'''
    params = (str(root), event, owner['platform'], owner['session_id'])
    if compared_refs:
        query += ' AND c.reference NOT IN (SELECT value FROM json_each(?))'
        params += (json.dumps(compared_refs),)
    return connection.execute(query, params)


def _input_response_records(connection, root, owner, event, text, context, state):
    """Locate reviewed candidates by comparison text and selection before reading their verdicts."""
    by_match = {}
    contract_state = None
    invalid_candidate = None
    observed_text = review_comparison_text(text)
    for reference, candidate_ref, payload in _input_review_candidates(connection, root, owner, event):
        try:
            candidate = _authenticated_record(candidate_ref, payload)
        except CompletionAssessmentError as exc:
            invalid_candidate = exc
            continue
        same_text = review_comparison_text(candidate['response_binding']['text']) == observed_text
        # Only a proof-backed candidate binds the model's recorded constraints and decisions.
        if context is not None and candidate.get('kind') != _SOURCE_RESPONSE_KIND and contract_state is None:
            ledger = ledger_access.load_ledger()
            fields = ledger.REVIEW_CONTEXT_FIELDS
            contract_state = state if any(key in state for key in fields) else ledger._session_header(
                connection, **owner, fields=fields)
        same_selection = context is not None and _same_review_selection(candidate, context, contract_state)
        # A matching draft of earlier work cannot explain a mismatch in the current selection.
        by_match.setdefault((same_selection, same_text), []).append((reference, candidate_ref, candidate))
    # An authenticated matching candidate for the current selection is independent
    # of a damaged historical candidate. Otherwise the damage prevents attribution.
    if invalid_candidate and (True, True) not in by_match:
        raise invalid_candidate
    if not by_match:
        return None
    same_selection, same_text = max(by_match)
    candidates = by_match[(same_selection, same_text)]
    originals = [row for row in candidates if row[2]['response_binding']['text'] == text]
    if originals:
        candidates = originals
    elif same_selection and same_text:
        # A different selection can rule out a presentation change. It cannot supply a verdict.
        if any(c['response_binding']['text'] == text for _, _, c in by_match.get((False, True), ())):
            same_text = False
    if not same_text or not same_selection:
        return same_text, same_selection, []
    records = []
    for reference, candidate_ref, candidate in candidates:
        reviewed = _stored(connection, 'core_completion_responses', reference)
        if candidate.get('kind') == _SOURCE_RESPONSE_KIND:
            bound = (candidate.get('owner') == owner and candidate['route'].get('input_event_id') == event
                     and reviewed.get('kind') == _SOURCE_RESPONSE_KIND)
        else:
            bound = (candidate.get('schema_version') == 'completion-assessment-candidate.v1'
                     and candidate['contract'].get('owner') == owner and candidate.get('input_event_id') == event
                     and reviewed.get('response_binding') == candidate.get('response_binding'))
        binding = candidate['response_binding']
        _require(bound and reviewed['candidate_reference'] == candidate_ref and candidate['intent_root'] == str(root)
                 and _valid_judgment(reviewed['judgment'], binding['binding_id'],
                                     {s['source_id'] for s in candidate['sources']}),
                 'assessment-invalid', 'Stored response review has an invalid candidate binding')
        records.append((candidate, reviewed))
    return same_text, same_selection, records


def _source_response_records(connection, root, owner, route, binding_id):
    """Resolve existing immutable records without rewriting their original keys."""
    rows = connection.execute('''SELECT c.reference, r.reference, c.payload_json
        FROM core_completion_candidates c LEFT JOIN core_completion_responses r
        ON json_extract(r.payload_json, '$.candidate_reference')=+c.reference
        WHERE json_extract(c.payload_json, '$.kind')=?
        AND json_extract(c.payload_json, '$.intent_root')=?
        AND json_extract(c.payload_json, '$.owner.platform')=?
        AND json_extract(c.payload_json, '$.owner.session_id')=?
        AND coalesce(json_extract(c.payload_json, '$.input_event_id'),
                     json_extract(c.payload_json, '$.route.input_event_id'))=?
        AND json_extract(c.payload_json, '$.response_binding.binding_id')=?
        ORDER BY r.reference IS NULL, c.rowid''',
        (_SOURCE_RESPONSE_KIND, str(root), owner['platform'], owner['session_id'], route['input_event_id'],
         binding_id))
    context = _response_review_context(route)
    records = []
    for reference, review, payload in rows:
        candidate = _authenticated_record(reference, payload)
        if _response_review_context(candidate['route']) == context:
            records.append((reference, candidate, review))
    return records


def _proof_in_answer(text):
    """A standalone block owns the complete draft, including its terminal line ending."""
    proof = extract_original_proof(text)
    return text if proof.strip() == text.strip() else proof


def _draft_claims(text, statements):
    """Locate each authored statement in the draft and retain the draft's original line endings."""
    detail = 'Name each source-backed claim with its exact statement from the explanation draft'
    _require(isinstance(statements, list) and statements
             and all(isinstance(s, str) and s.strip() for s in statements), 'response-unbound', detail)
    claims = [s.replace('\r\n', '\n') for s in statements]
    _require(len(claims) == len(set(claims)), 'response-unbound', detail)
    draft = text.replace('\r\n', '\n')
    # Each CRLF before a comparison offset adds one character to the original offset.
    crlf = [match.start() - i for i, match in enumerate(re.finditer('\r\n', text))]

    def original_offset(position):
        return position + bisect_left(crlf, position)

    for statement, claim in zip(statements, claims):
        start = draft.find(claim)
        _require(start >= 0, 'response-unbound', detail)
        # Exact wording disambiguates two spans that differ only in line endings.
        originals = set()
        while start >= 0:
            original = text[original_offset(start):original_offset(start + len(claim))]
            if original == statement:
                break
            originals.add(original)
            start = draft.find(claim, start + 1)
        else:
            _require(len(originals) == 1, 'response-unbound', 'The selected claim matches different original line endings')
        yield original


def _reply_at_delivery(core, root, owner, db, key, *, include_text):
    reply = core.read_reply_text(db, **owner, key=key, include_text=include_text)
    sequence = reply['registration_sequence']
    route = None
    if sequence is not None:
        route = core.read_response_route_at(root=root, **owner, registration_sequence=sequence, transaction=db)
        _require(route['input_event_id'] == reply['input_event_id'], 'response-unbound',
                 'The recorded registration belongs to another input')
    return dict(reply, route=route)


def _reply_target(reply):
    route = reply['route']
    _require(route is not None and route['digest_verification'] == 'verified',
             'response-unbound', 'No verified work selection was established for this reply')
    return dict(reply_key=reply['reply_key'], input_event_id=reply['input_event_id'],
                registration_sequence=reply['registration_sequence'], route_digest=route['response_route_digest'])


def _reply_bindings(reply, verified_at, work_unit_id, spans):
    """A block names its criteria. For prose the reviewer points at original character ranges."""
    text = reply['text']
    if not looks_like_evidence_claim(text):
        _require(verified_at is None and work_unit_id is None and spans, 'response-unbound',
                 'Identify each source-backed statement by its start and exclusive end in the reply')
        seen = set()
        for index, span in enumerate(spans):
            start, end = span
            _require(type(start) is type(end) is int and 0 <= start < end <= len(text)
                     and text[start:end].strip() and (start, end) not in seen,
                     'response-unbound', 'Each claim must identify a distinct nonempty span of this reply')
            seen.add((start, end))
            yield dict(claim_index=index, start=start, end=end)
        return
    _require(not spans, 'response-unbound', 'The report block already identifies its claims')
    parsed, _ = _parse_completion(extract_original_proof(text), verified_at, None)
    route = reply['route']
    units = route['selected_work_unit_ids']
    if work_unit_id is None and len(units) == 1:
        work_unit_id = units[0]
    _require(work_unit_id in units, 'criterion-unbound', 'Identify one work unit selected for this reply')
    criteria = {row['criterion_id']: row for row in route['selected_criteria']
                if row['work_unit_id'] == work_unit_id}
    for index, entry in enumerate(parsed['claims']):
        for name in re.split(r'[,;\s]+', entry['criterion']):
            _require(name in criteria, 'criterion-unbound', 'Claim outside the selection made for this reply')
            yield dict(claim_index=index, criterion={k: criteria[name][k]
                       for k in ('work_unit_id', 'contract_revision', 'id')})


def prepare_reply_review(source, reply_key, *, source_paths, verified_at=None, work_unit_id=None, claim_spans=None):
    """Bind sources and claims to a delivered reply without storing or returning a second copy."""
    core, root, owner = _coordinates(source)
    with core._read_connection(root) as db:
        reply = _reply_at_delivery(core, root, owner, db, reply_key, include_text=True)
    target = _reply_target(reply)
    bindings = list(_reply_bindings(reply, verified_at, work_unit_id, claim_spans))
    for binding in bindings:
        # For prose the reviewer chooses the order. Only the original span identifies a claim.
        position = (binding['start'], binding['end']) if 'start' in binding else binding
        binding['binding_id'] = json_digest([target, position])
    _require(source_paths, 'source-unavailable', 'Identify the original sources inspected for this reply')
    candidate = dict(kind=_REPLY_KIND, owner=owner, intent_root=str(root), target=target, verified_at=verified_at,
                     sources=_reference_sources(source_paths), bindings=bindings,
                     response_binding=dict(binding_id=json_digest(target)))
    ref = json_digest(candidate)
    with core._transaction(root) as db:
        _schema(db)
        db.execute('INSERT OR IGNORE INTO core_completion_candidates VALUES (?,?,?)',
                   (ref, reply_key, canonical_json(candidate)))
    return review_receipt(dict(candidate, reply_key=reply_key, candidate_reference=ref))


def _review_status(reviews):
    """Keep disagreements on the same claim or whole reply visible across reviews."""
    votes = {}
    for review in reviews:
        for judgment in [*review['claims'], review['response']]:
            votes.setdefault(judgment['binding_id'], set()).add(judgment['verdict'])
    if not votes:
        return 'unreviewed'
    if any({'supported', 'unsupported'} <= verdicts for verdicts in votes.values()):
        return 'conflict'
    for verdict in ('unsupported', 'unavailable'):
        if any(verdict in verdicts for verdicts in votes.values()):
            return verdict
    return 'reviewed'


def _reply_reviews(db, owner, reply):
    """Follow only this reply's judgments. Never choose a winner or reopen old evidence."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='core_completion_responses'").fetchone():
        return []
    reviews = []
    for reference, payload in db.execute('SELECT reference,payload_json FROM core_completion_responses WHERE lookup_key=?',
                                         (reply['reply_key'],)):
        record = _authenticated_record(reference, payload)
        candidate = _stored(db, 'core_completion_candidates', record['candidate_reference'])
        _require(candidate.get('kind') == _REPLY_KIND and candidate['owner'] == owner
                 and candidate['target'] == _reply_target(reply), 'response-unbound', 'Review for a different reply')
        reviews.append(dict(response_reference=reference, candidate_reference=record['candidate_reference'],
                            claims=record['judgments'], response=record['judgment'],
                            **review_receipt(candidate)))
    return reviews


def read_reply(source, reply_key, *, include_text=True):
    """Return the named reply, its original selection and any reviews, even after a later input."""
    core, root, owner = _coordinates(source)
    with core._read_connection(root) as db:
        reply = _reply_at_delivery(core, root, owner, db, reply_key, include_text=include_text)
        reply['reviews'] = _reply_reviews(db, owner, reply)
    reply['review_status'] = _review_status(reply['reviews'])
    return reply


def prepare_response_review(source, *, response_text, source_paths, verified_at=None,
                            reuse_candidate=None, work_unit_id=None,
                            claim_statements=None):
    """Retain the complete answer and return references for the two judgments.

    Source timestamps remain in the original bytes. observed_at dates this
    inspection only, never the business result described by those sources.
    """
    _require(isinstance(response_text, str) and bool(response_text.strip()),
        'response-unbound', 'A complete response draft is required')
    marker = looks_like_evidence_claim(response_text)
    if marker or reuse_candidate:
        _require(claim_statements is None, 'response-unbound',
            'Completion claim bindings come from the original proof block')
        proof = _proof_in_answer(response_text) if marker else None
        if not reuse_candidate:
            _require(isinstance(verified_at, str) and bool(verified_at),
                'proof-invalid', 'Completion evidence requires its original verification time')
        return review_receipt(prepare_assessment(source, proof=proof, verified_at=verified_at,
            source_paths=source_paths, reuse_candidate=reuse_candidate,
            work_unit_id=work_unit_id, response_text=response_text))
    core, root, owner = _coordinates(source)
    _require(verified_at is None, 'response-unbound', 'An explanation does not create a verification timestamp')
    _require(bool(source_paths), 'source-unavailable', 'Explanation sources are required')
    bindings = []
    for index, statement in enumerate(_draft_claims(response_text, claim_statements)):
        binding = dict(claim_index=index, claim=statement)
        binding['binding_id'] = json_digest(binding)
        bindings.append(binding)
    with core._transaction(root) as connection:
        route = _current_response_context(core, root, owner, connection)[1]
        _require(isinstance(route, dict), 'route-unavailable', 'Original owned route snapshot is required')
        response = dict(text=response_text, purpose='explanation')
        response['binding_id'] = json_digest(response)
        candidate = dict(kind=_SOURCE_RESPONSE_KIND, intent_root=str(root), owner=owner,
            route=route_comparison_view(route), sources=_reference_sources(source_paths),
            bindings=bindings, response_binding=response)
        _schema(connection)
        key = _response_review_key(root, owner, route, response_text)
        retained = _source_response_records(connection, root, owner, route, response['binding_id'])
        for reference, original, _ in retained:
            if ({k: v for k, v in original.items() if k not in {'observed_at', 'route'}}
                    == {k: v for k, v in candidate.items() if k != 'route'}):
                return review_receipt(dict(original, candidate_reference=reference))
        candidate['observed_at'] = datetime.now(timezone.utc).isoformat()
        reference = json_digest(candidate)
        connection.execute('INSERT OR IGNORE INTO core_completion_candidates VALUES (?,?,?)',
            (reference, key, canonical_json(candidate)))
    return review_receipt(dict(candidate, candidate_reference=reference))


def _validate_response_review(candidate, root, owner, route):
    _require(candidate.get('kind') == _SOURCE_RESPONSE_KIND
        and candidate.get('intent_root') == str(root) and candidate.get('owner') == owner
        and _response_review_context(candidate['route']) == _response_review_context(route),
        'response-unbound', 'Explanation review must retain its exact owner, input and selected contract')


def record_response_review(source, candidate_reference, review, *, context_use_judgments=None,
                           expected_input_event_id=None, transaction=None):
    """Commit both judgments and return their receipt without echoing the draft."""
    _require(isinstance(review, dict) and set(review) == {'claims', 'response'}
        and isinstance(review['claims'], list), 'response-assessment-required',
        'One review must contain claims and response judgments')
    core, root, owner = _coordinates(source)
    if context_use_judgments is not None:
        _require(isinstance(expected_input_event_id, str) and bool(expected_input_event_id),
            'input-unbound', 'Post-use judgments require the input ID of the response under review')
        from response_context_use import record_use_judgments
        with core._transaction(root, transaction=transaction) as connection:
            result = record_response_review(source, candidate_reference, review,
                expected_input_event_id=expected_input_event_id, transaction=connection)
            judgment_receipt = record_use_judgments(source, expected_input_event_id,
                context_use_judgments, transaction=connection)
            return dict(result, context_use_judgments=judgment_receipt)
    with core._transaction(root, transaction=transaction) as connection:
        candidate = _stored(connection, 'core_completion_candidates', candidate_reference)
        if candidate.get('kind') == _REPLY_KIND:
            _require(expected_input_event_id is None, 'input-unbound',
                     'Record current context use separately from the review of a delivered reply')
            return _record_reply_review(core, root, owner, connection, candidate_reference, candidate, review)
        if expected_input_event_id is not None:
            # A source may have been read on an earlier input. Its post-use judgment belongs to this answer.
            _require(_review_input_event(candidate) == expected_input_event_id, 'input-unbound',
                'The response review and post-use judgments must name the same input')
        judgment = review['response']
        if candidate.get('schema_version') == 'completion-assessment-candidate.v1':
            _require(candidate.get('response_binding') is not None, 'response-unbound',
                'Prepare the complete response draft before recording its review')
            result = _record_completion(core, root, owner, connection, candidate_reference,
                                        candidate, review['claims'], judgment)
            supported = all(j['verdict'] == 'supported' for j in review['claims'] + [judgment])
            result['status'] = 'reviewed' if supported else 'unsupported'
            return review_receipt(result)
        route = candidate.get('route')
        _validate_response_review(candidate, root, owner, route)
        _validate_claim_judgments(candidate, review['claims'])
        _require(_valid_judgment(judgment, candidate['response_binding']['binding_id'],
            {s['source_id'] for s in candidate['sources']}), 'response-assessment-required',
            'Review the complete explanation against identified sources with an explicit rationale')
        # The response model makes per-claim and whole-response judgments of these immutable bytes; Core records them.
        # Current lookup independently checks whether their live sources changed.
        payload = dict(kind=candidate['kind'], candidate_reference=candidate_reference,
            judgments=review['claims'], judgment=judgment)
        key = _response_review_key(root, owner, route, candidate['response_binding']['text'])
        previous = [row[0] for row in connection.execute('''SELECT reference FROM core_completion_responses
            WHERE json_extract(payload_json, '$.candidate_reference')=?''', (candidate_reference,))]
        reference = json_digest(payload)
        if previous:
            _require(len(previous) == 1 and _stored(connection, 'core_completion_responses', previous[0]) == payload,
                'assessment-conflict', 'This explanation candidate already has an immutable review')
        else:
            _require_declaration_for_current_selection(core, root, owner, connection, candidate)
            _require_record_sources(candidate, review['claims'] + [judgment], storage_root=root)
        connection.execute('INSERT OR IGNORE INTO core_completion_responses VALUES (?,?,?)',
            (reference, key, canonical_json(payload)))
    supported = all(j['verdict'] == 'supported' for j in review['claims'] + [judgment])
    result = dict(response_reference=reference, status='reviewed' if supported else 'unsupported')
    return result


def _record_reply_review(core, root, owner, db, ref, candidate, review):
    key = candidate['target']['reply_key']
    reply = _reply_at_delivery(core, root, owner, db, key, include_text=False)
    _require(candidate['owner'] == owner and candidate['intent_root'] == str(root)
             and candidate['target'] == _reply_target(reply),
             'response-unbound', 'The review must identify the delivered reply and its original selection')
    claims, response = review['claims'], review['response']
    _validate_claim_judgments(candidate, claims)
    _require(_valid_judgment(response, candidate['response_binding']['binding_id'],
                            {s['source_id'] for s in candidate['sources']}),
             'response-assessment-required', 'Judge the entire reply against its original objective and sources')
    record = dict(kind=_REPLY_KIND, candidate_reference=ref, judgments=claims, judgment=response)
    reference = json_digest(record)
    if not db.execute('SELECT 1 FROM core_completion_responses WHERE reference=?', (reference,)).fetchone():
        _require_record_sources(candidate, claims + [response], storage_root=root)
        db.execute('INSERT INTO core_completion_responses VALUES (?,?,?)', (reference, key, canonical_json(record)))
    else:
        _stored(db, 'core_completion_responses', reference)
    return dict(reply_key=key, response_reference=reference, status=_review_status([review]))


def _lookup_source_response(root, owner, route, rows):
    current, source_issues = [], {}
    for candidate, reviewed in rows:
        _validate_response_review(candidate, root, owner, route)
        _validate_claim_judgments(candidate, reviewed['judgments'])
        issues = _source_issues(candidate,
            {sid for j in reviewed['judgments'] + [reviewed['judgment']] for sid in j['source_ids']}, storage_root=root)
        if issues:
            source_issues.update(issues)
        else:
            current.append(reviewed)
    # Earlier source snapshots remain immutable evidence, but cannot authenticate
    # this answer against source bytes that have since changed.
    if not current:
        raise CompletionAssessmentError(next(iter(source_issues.values()), 'source-changed'),
            'Explanation source changed or is unavailable', source_issues=source_issues,
            response_reference=json_digest(rows[0][1]) if len(rows) == 1 else None)
    _require(len(current) == 1, 'response-unbound', 'One current review must identify the explanation.')
    reviewed = current[0]
    if not all(j['verdict'] == 'supported' for j in reviewed['judgments'] + [reviewed['judgment']]):
        raise CompletionAssessmentError('response-unsupported', 'The recorded review must support the exact explanation',
                                        response_reference=json_digest(reviewed))
    return reviewed


def _same_review_selection(candidate, route_context, state):
    """Compare each authenticated candidate with the frozen selection of the latest registration."""
    if candidate.get('kind') == _SOURCE_RESPONSE_KIND:
        return _response_review_context(candidate['route']) == route_context
    contract = _contract_view(candidate['contract'])
    unit = contract['work_unit_id']
    if not any(u['work_unit_id'] == unit and u['contract_revision'] == contract['contract_revision']
               for u in route_context['work_units']):
        return False
    selected = [c for c in route_context['selected_criteria'] if c['work_unit_id'] == unit]
    return (sorted(contract['criteria'], key=lambda c: c['id']) == selected
            and contract['relevant_context'] == _relevant_context(state))


def _authenticate_explanation(source, root, owner, connection, text, selection, matching):
    route = selection.route
    # Keep every source snapshot of the identified draft.
    _require(len({c['response_binding']['text'] for c, _ in matching}) == 1, 'response-unbound',
             'Several reviewed drafts match. The response model must identify the reviewed original before delivery.')
    sourced = [(c, r) for c, r in matching if c.get('kind') == _SOURCE_RESPONSE_KIND]
    if sourced:
        direct = _lookup_source_response(root, owner, route, sourced)
        _require(all(r['judgment']['verdict'] == 'supported' for _, r in matching),
                 'response-unbound', 'The response model must resolve conflicting reviews of the same explanation.')
        return direct
    _require(len(matching) == 1, 'review-selection-unavailable',
             'The recorded review cannot be applied to the current selection.')
    candidate, reviewed = matching[0]
    contract = candidate['contract']
    if route['status'] == 'ready':
        contract, _, _ = _selected_contract(selection.state, route, owner, contract['work_unit_id'])
    _require(_contract_view(candidate['contract']) == _contract_view(contract), 'response-unbound',
             'The recorded review belongs to a different work contract')
    _require(candidate.get('reuse_candidate'),
        'response-unbound', 'The explanation must retain its owned original proof')
    return _read_assessment(source, contract, candidate['proof'], candidate['verified_at'],
        transaction=connection, answer=(reviewed, candidate, text))


def _lookup_registered_review(source, root, owner, connection, text, selection):
    matching = _registered_drafts(root, owner, connection, text, selection)
    return _authenticate_explanation(source, root, owner, connection, text, selection, matching)


class RecordedReview(NamedTuple):
    """The model's stored decision. Only a live lookup can return a VerifiedAssessment for reuse."""
    response_reference: str
    verdict: str
    claims: list | None


def _recorded_review(connection, rows, text, *, completion):
    """Follow the selected answer's references without reopening files or authorizing new work."""
    if completion and len(rows) > 1:
        _require(len({r.get('assessment_reference') for _, r in rows}) == 1, 'assessment-required',
                 'Several claim reviews match this completion block.')
        raise CompletionAssessmentError('response-assessment-required', 'Several answers cite the same claim review.')
    _require(len({c['response_binding']['text'] for c, _ in rows}) == 1,
             'response-unbound', 'Several original drafts match this answer.')
    direct = [(c, r) for c, r in rows if c.get('kind') == _SOURCE_RESPONSE_KIND]
    if direct:
        _require(not completion and len(direct) == 1, 'response-unbound',
                 'One recorded review must identify the explanation.')
        candidate, reviewed = direct[0]
        _validate_claim_judgments(candidate, reviewed['judgments'])
        verdict = reviewed['judgment']['verdict']
        _require(all(r['judgment']['verdict'] == verdict for _, r in rows),
                 'response-unbound', 'The recorded reviews disagree about this explanation.')
        if any(j['verdict'] != 'supported' for j in reviewed['judgments']):
            verdict = 'unsupported'
        return RecordedReview(json_digest(reviewed), verdict, None)
    _require(len(rows) == 1, 'review-selection-unavailable', 'Several reviews refer to the selected work.')
    draft, reviewed = rows[0]
    _require(completion or draft.get('reuse_candidate'), 'response-unbound',
             'The explanation must retain its original proof.')
    reference = reviewed['assessment_reference']
    assessment = _stored(connection, 'core_completion_assessments', reference)
    original = _stored(connection, 'core_completion_candidates', assessment['candidate_reference'])
    _check_proof_binding(reviewed, draft, original, reference, text)
    _require(original['intent_root'] == draft['intent_root'] and assessment.get('candidate', original) == original,
             'assessment-invalid', 'The claim review names a different original.')
    _validate_claim_judgments(original, assessment['judgments'])
    judgments = {j['binding_id']: j['verdict'] for j in assessment['judgments']}
    claims = [dict(claim_index=b['claim_index'], criterion_id=b['criterion']['id'], verdict=judgments[b['binding_id']])
              for b in original['bindings']]
    return RecordedReview(json_digest(reviewed), reviewed['judgment']['verdict'], claims)


def _registered_drafts(root, owner, connection, text, selection, *, completion=False):
    """Match historical reviews to the observed selection. A stale registration can only yield a diagnostic."""
    state, route, withdrawn = selection
    event = state.get('canonical_input_event_id')
    if not event or not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='core_completion_responses'").fetchone():
        raise ResponseReviewNotRecorded()
    context = (_response_review_context(route) if route and route['input_event_id'] == event
               and not state.get('pending_audit_event') else None)
    records = _input_response_records(connection, root, owner, event, text, context, state)
    if not records or not records[0]:
        raise ResponseReviewNotRecorded()
    same_text, same_selection, matching = records
    if same_selection and route['status'] == 'ready':
        return matching
    if same_text and same_selection and withdrawn and all(c.get('kind') == _SOURCE_RESPONSE_KIND
            or c['contract']['work_unit_id'] == withdrawn['work_unit_id'] for c, _ in matching):
        try:
            original = _recorded_review(connection, matching, text, completion=completion)
        except CompletionAssessmentError as exc:
            if exc.reason not in {'response-unbound', 'review-selection-unavailable'}:
                raise
        else:
            if original.verdict == 'supported' and all(j['verdict'] == 'supported' for j in original.claims or []):
                raise CompletionAssessmentError('review-criterion-withdrawn',
                    f"The criterion {withdrawn['id']} selected for this review "
                    f"({withdrawn['work_unit_id']}, revision {withdrawn['contract_revision']}) is no longer selectable.")
    raise CompletionAssessmentError('review-selection-unavailable',
        'The recorded review cannot be applied to the current selection.')


def _parse_completion(proof, verified_at, response_text):
    _require(isinstance(proof, str) and bool(proof.strip()), 'proof-invalid', 'Original proof is required')
    try:
        when = parse_timestamp(verified_at)
        _require(when is not None, 'proof-invalid', 'Original time needs an ISO 8601 form with a timezone')
        parsed = parse_original_completion_evidence(proof, allow_partial=True, allow_failed_completion=True)
        report_only = response_text is not None and not looks_like_evidence_claim(response_text)
        if response_text is not None:
            _require(isinstance(response_text, str) and bool(response_text.strip()),
                'response-unbound', 'The complete response must be nonempty text')
            if not report_only:
                _require(extract_original_proof(response_text).strip() == proof.strip(),
                    'response-unbound', 'A completion response must retain the exact original proof block')
    except (ValueError, TypeError, AttributeError) as exc:
        raise CompletionAssessmentError('proof-invalid', str(exc)) from exc
    return parsed, report_only


def prepare_assessment(source, *, proof, verified_at, source_paths, reuse_candidate=None,
                       work_unit_id=None, response_text=None, transaction=None):
    """Snapshot explicit observation paths and canonical conditions for review.

    Native answer producers use prepare_response_review and record_response_review;
    proof-only records do not satisfy the check that Core code's Stop script runs on a complete answer.
    Reuse copies a prior candidate's actual bytes/time for recording correction;
    it never reads a changed file and presents it as the original observation.
    """
    core, root, owner = _coordinates(source)
    if reuse_candidate:
        _require(core.storage_is_initialized(root), 'assessment-required', 'Referenced review record is unavailable')
    else:
        parsed, report_only = _parse_completion(proof, verified_at, response_text)
    with core._transaction(root, transaction) as connection:
        if reuse_candidate:
            old = _stored(connection, 'core_completion_candidates', reuse_candidate)
            if response_text is not None:
                if proof is None:
                    proof = old['proof']
                if verified_at is None:
                    verified_at = old['verified_at']
            parsed, report_only = _parse_completion(proof, verified_at, response_text)
        contract, event, selected = _current_contract(core, root, owner, connection, work_unit_id)
        _schema(connection)
        if reuse_candidate:
            _require(old['contract']['owner'] == owner and old['intent_root'] == str(root)
                and old['contract']['work_unit_id'] == contract['work_unit_id'] and not source_paths
                and old['verified_at'] == verified_at, 'assessment-invalid', 'Reuse preserves original owner, sources and time')
            sources = _record_source_references(old['sources'], root, owner, reuse_candidate)
            if proof.strip() == old['proof'].strip():
                proof = old['proof']
        else:
            try:
                sources = _reference_sources(source_paths)
            except OSError as exc:
                raise CompletionAssessmentError('source-unavailable', str(exc)) from exc
        rows = {row['id']: row for row in contract['criteria']}
        selected_ids = {r['criterion_id'] for r in selected if r['work_unit_id'] == contract['work_unit_id']}
        bindings = []
        for index, entry in enumerate(parsed['claims']):
            for criterion_id in re.split(r'[,;\s]+', entry['criterion']):
                _require(criterion_id in rows and criterion_id in selected_ids and rows[criterion_id]['selectable'],
                    'criterion-unbound', 'Proof must bind a current selected canonical criterion')
                binding = dict(criterion=rows[criterion_id], claim_index=index,
                    claim=entry['claim'], evidence=entry['evidence'], declared_verdict=entry['verdict'])
                binding['binding_id'] = json_digest(binding)
                bindings.append(binding)
        candidate = dict(schema_version='completion-assessment-candidate.v1', intent_root=str(root),
            input_event_id=event, contract=contract, proof=proof, proof_digest=text_digest(proof),
            verified_at=verified_at, sources=sources, bindings=bindings,
            reuse_candidate=reuse_candidate)
        if response_text is not None:
            response = dict(text=response_text, proof_digest=text_digest(proof))
            if report_only:
                _require(bool(reuse_candidate) and old['proof'] == proof and _contract_view(old['contract']) == _contract_view(contract),
                    'response-unbound', 'An explanation must reuse an original reviewed proof under its current owned contract')
                original = lookup_assessment(source, contract, proof, verified_at, transaction=connection)
                _require(all(j['verdict'] == 'supported' for j in original.judgments),
                    'assessment-unsupported', 'An explanation requires supported original judgments')
                response['purpose'] = 'explanation'
            response['binding_id'] = json_digest(response)
            candidate['response_binding'] = response
        reference = json_digest(candidate)
        connection.execute('INSERT OR IGNORE INTO core_completion_candidates VALUES (?,?,?)',
            (reference, _lookup_key(contract, proof, verified_at), canonical_json(candidate)))
    return dict(candidate, candidate_reference=reference)


def _valid_judgment(judgment, binding_id, source_ids):
    return (isinstance(judgment, dict) and set(judgment) == {'binding_id', 'verdict', 'source_ids', 'rationale'}
        and judgment['binding_id'] == binding_id
        and judgment['verdict'] in {'supported', 'unsupported', 'unavailable'}
        and isinstance(judgment['rationale'], str) and bool(judgment['rationale'].strip())
        and isinstance(judgment['source_ids'], list)
        and all(isinstance(sid, str) for sid in judgment['source_ids'])
        and len(judgment['source_ids']) == len(set(judgment['source_ids']))
        and set(judgment['source_ids']) <= source_ids
        and (judgment['verdict'] != 'supported' or bool(judgment['source_ids'])))


def _validate_claim_judgments(candidate, judgments):
    source_ids = {s['source_id'] for s in candidate['sources']}
    bindings = {b['binding_id'] for b in candidate['bindings']}
    _require(isinstance(judgments, list) and len(judgments) == len(bindings),
        'assessment-invalid', 'Every claim binding needs one separate source judgment')
    seen = set()
    for judgment in judgments:
        binding_id = judgment.get('binding_id') if isinstance(judgment, dict) else None
        _require(isinstance(binding_id, str) and binding_id in bindings and binding_id not in seen
            and _valid_judgment(judgment, binding_id, source_ids),
            'assessment-invalid', 'Judgment must connect exact bindings, inspected sources and rationale')
        seen.add(binding_id)


def record_assessment(source, candidate_reference, judgments, *, response_judgment=None, transaction=None):
    """Record the response model's explicit binding/source judgments append-only.

    A rationale is review evidence, not a machine-verifiable semantic proof.
    Missing observations should be recorded unavailable, never guessed pass.
    Response review covers the entire displayed candidate, including prose
    outside its proof. It appends to, and never rewrites, original proof review.
    """
    core, root, owner = _coordinates(source)
    with core._transaction(root, transaction) as connection:
        candidate = _stored(connection, 'core_completion_candidates', candidate_reference)
        return _record_completion(core, root, owner, connection, candidate_reference,
                                  candidate, judgments, response_judgment)


def _record_completion(core, root, owner, connection, candidate_reference, candidate, judgments, response_judgment):
    """Append the review using the candidate authenticated in this transaction."""
    _require(candidate.get('schema_version') == 'completion-assessment-candidate.v1'
        and candidate.get('intent_root') == str(root) and candidate.get('contract', {}).get('owner') == owner
        and isinstance(candidate.get('input_event_id'), str) and bool(candidate['input_event_id']),
        'owner-mismatch', 'Review must retain its original owner, input and contract')
    contract, event = candidate['contract'], candidate['input_event_id']
    source_ids = {s['source_id'] for s in candidate['sources']}
    _validate_claim_judgments(candidate, judgments)
    response = candidate.get('response_binding')
    _require((response is None and response_judgment is None)
        or (response is not None and _valid_judgment(response_judgment, response['binding_id'], source_ids)),
        'response-assessment-required', 'The review must cover the complete response as well as its claim bindings')
    # Recording a judgment preserves its original snapshots; it does not
    # attest that the same proof satisfies the latest work or source state.
    key = _lookup_key(contract, candidate['proof'], candidate['verified_at'])
    previous = _matching_assessments(connection, root, owner, contract, candidate['proof'], candidate['verified_at'])
    _require(len(previous) <= 1, 'assessment-conflict', 'One original claim review is required')
    if previous:
        reference, old, original_candidate = previous[0]
        if response is None:
            _require(old['candidate_reference'] == candidate_reference and old['judgments'] == judgments,
                     'assessment-conflict', 'An immutable assessment already exists for this original proof')
        else:
            # A later response review retains the response model's original per-claim observations and verdicts.
            # Core records its new whole-response rationale and wording separately.
            def decisions(bindings, rows):
                names = {b['binding_id']: json_digest(_binding_comparison(b)) for b in bindings}
                return {names[j['binding_id']]: (j['verdict'], sorted(j['source_ids'])) for j in rows}
            _require(_same_sources(original_candidate['sources'], candidate['sources'])
                and [_binding_comparison(b) for b in original_candidate['bindings']]
                    == [_binding_comparison(b) for b in candidate['bindings']]
                and decisions(original_candidate['bindings'], old['judgments'])
                    == decisions(candidate['bindings'], judgments),
                'assessment-conflict', 'Response review cannot replace original observations or proof judgments')
    else:
        _require_declaration_for_current_selection(core, root, owner, connection, candidate)
        _require_record_sources(candidate, judgments + ([response_judgment] if response_judgment else []),
                                storage_root=root)
        original = {k: v for k, v in candidate.items() if k != 'response_binding'}
        original_reference = json_digest(original)
        connection.execute('INSERT OR IGNORE INTO core_completion_candidates VALUES (?,?,?)',
            (original_reference, key, canonical_json(original)))
        payload = dict(candidate_reference=original_reference,
            judgments=judgments, assessed_at=datetime.now(timezone.utc).isoformat())
        reference = json_digest(payload)
        connection.execute('INSERT INTO core_completion_assessments VALUES (?,?,?)', (reference, key, canonical_json(payload)))
    result = dict(assessment_reference=reference, candidate_reference=candidate_reference)
    if response is not None:
        # Earlier completion keys omitted the input. Some older writers also trimmed the draft.
        # Authenticate both fields on the candidate before using a matching index entry.
        identity = dict(assessment_reference=reference, body=response['text'])
        response_key = json_digest(dict(identity, input_event_id=event))
        trimmed = dict(identity, body=response['text'].strip())
        rows = connection.execute('''SELECT reference, json_extract(payload_json, '$.candidate_reference'),
                json_extract(payload_json, '$.response_binding.text')
            FROM core_completion_responses WHERE lookup_key IN (?,?,?,?)''',
            (response_key, json_digest(dict(trimmed, input_event_id=event)),
             json_digest(identity), json_digest(trimmed)))
        prior = []
        for response_ref, retained_ref, recorded_text in rows:
            original = candidate if retained_ref == candidate_reference else _stored(
                connection, 'core_completion_candidates', retained_ref)
            binding = original.get('response_binding')
            _require(binding and binding['text'] == recorded_text, 'assessment-invalid',
                     'The retained response text differs from its reviewed candidate')
            if recorded_text != response['text'] or original['input_event_id'] != event:
                continue
            retained = _stored(connection, 'core_completion_responses', response_ref)
            _require(retained['response_binding'] == binding, 'assessment-invalid',
                     'The retained judgment differs from its original response binding')
            if retained['assessment_reference'] == reference and binding == response:
                prior.append((response_ref, retained))
        if prior:
            _require(len(prior) == 1 and prior[0][1]['judgment'] == response_judgment, 'assessment-conflict',
                     'The exact response already has an immutable recorded response review')
            result['response_reference'] = prior[0][0]
        else:
            if previous:
                # This answer makes a new claim against an existing observation.
                _require_declaration_for_current_selection(core, root, owner, connection, candidate)
                if response_judgment['verdict'] == 'supported':
                    _require_record_sources(candidate, judgments + [response_judgment], storage_root=root)
            payload = dict(assessment_reference=reference, candidate_reference=candidate_reference,
                response_binding=response, judgment=response_judgment, reviewed_at=datetime.now(timezone.utc).isoformat())
            response_reference = json_digest(payload)
            connection.execute('INSERT INTO core_completion_responses VALUES (?,?,?)',
                (response_reference, response_key, canonical_json(payload)))
            result['response_reference'] = response_reference
    return result


def lookup_assessment(source, contract, proof, verified_at, *, transaction=None):
    """Authenticate retained Core review; current routing is unnecessary for reads."""
    return _read_assessment(source, contract, proof, verified_at, transaction=transaction)


def _read_assessment(source, contract, proof, verified_at, *, transaction, answer=None):
    """Locate an exact original review by contract, proof and observation time."""
    core, root, owner = _coordinates(source)
    _require(contract.get('owner') == owner, 'owner-mismatch', 'Review belongs to another owner')
    with core._read_connection(root, transaction) as connection:
        _require(connection is not None and connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='core_completion_assessments'").fetchone(),
            'assessment-required', 'The response model must review the original proof and record its judgments through completion_assessment.py')
        rows = _matching_assessments(connection, root, owner, contract, proof, verified_at)
        _require(len(rows) == 1, 'assessment-required', 'One exact original claim review is required')
        return _verify_claim_review(root, rows[0], contract, proof, verified_at, answer=answer)


def _verify_claim_review(root, record, contract, proof, verified_at, *, answer=None):
    """Check live sources for the authenticated record selected in this transaction."""
    assessment_reference, payload, candidate = record
    _require(('candidate' not in payload or candidate == payload['candidate']) and candidate['intent_root'] == str(root),
             'assessment-invalid', 'Review candidate differs from its stored record or the intent ledger root')
    cited = {sid for j in payload['judgments'] for sid in j['source_ids']}
    response_reference, response_sources = None, set()
    if answer is not None:
        reviewed, draft, text = answer
        _check_proof_binding(reviewed, draft, candidate, assessment_reference, text)
        response_reference = json_digest(reviewed)
        response_sources = set(reviewed['judgment']['source_ids'])
    if answer is not None and draft['sources'] != candidate['sources']:
        # A retained reference can use different storage for the same original.
        issues = _source_issues(candidate, cited, storage_root=root)
        issues.update(_source_issues(draft, response_sources, storage_root=root))
    else:
        issues = _source_issues(candidate, cited | response_sources, storage_root=root)
    result = VerifiedAssessment(payload, _SEAL, issues, candidate=candidate,
                                response_reference=response_reference)
    coverage = assessment_coverage(result, contract, proof, verified_at)
    # A later failure to reread evidence does not erase the recorded verdict.
    if answer is not None and reviewed['judgment']['verdict'] != 'supported':
        raise UnsupportedProofResponse(result)
    if issues and (not coverage or response_sources.intersection(issues)):
        raise CompletionAssessmentError(next(iter(issues.values())),
            'Reviewed observation sources changed or are unavailable',
            source_issues=issues, response_reference=response_reference)
    return result


def lookup_current_proof(source, proof, *, transaction=None, work_unit_id=None):
    """Resolve delivered controls to one reviewed original; retain its bytes/time."""
    core, root, owner = _coordinates(source)
    with core._read_connection(root, transaction) as connection:
        _require(connection is not None, 'assessment-required', 'Owning claim review is unavailable')
        state, route = core.read_response_context(root=root, **owner, transaction=connection)
        exact, equivalent = _matching_proof_reviews(owner, connection, proof, state, route, work_unit_id)
        return _one_claim_review(root, exact or equivalent)


def _matching_proof_reviews(owner, connection, proof, state, route, work_unit_id=None, *, for_answer=False):
    """Collect proof records for the selected contracts without choosing an answer."""
    _require_current_route(state, route)
    units = [work_unit_id] if work_unit_id is not None else route['selected_work_unit_ids']
    contracts = [_selected_contract(state, route, owner, unit)[0] for unit in units]
    _require(connection.execute("SELECT 1 FROM sqlite_master WHERE name='core_completion_assessments'").fetchone(),
             'assessment-required', 'The response model must review the original proof and record its judgments through completion_assessment.py')
    exact, equivalent = [], []
    comparison = review_comparison_text(proof)
    for contract in contracts:
        rows = connection.execute('''SELECT a.reference, a.payload_json, c.payload_json
            FROM core_completion_assessments a
            JOIN core_completion_candidates c ON c.reference=json_extract(a.payload_json, '$.candidate_reference')
            WHERE json_extract(c.payload_json, '$.contract.owner.platform')=? AND
            json_extract(c.payload_json, '$.contract.owner.session_id')=? AND
            json_extract(c.payload_json, '$.contract.work_unit_id')=?''',
            (owner['platform'], owner['session_id'], contract['work_unit_id']))
        for record in _claim_reviews(rows):
            candidate = record.candidate
            if _contract_view(candidate['contract']) != _contract_view(contract):
                continue
            if candidate['proof'] == proof:
                exact.append(record)
            else:
                # Older proofs can include a following code paragraph. Only the complete
                # answer comparison can establish that those code bytes still match.
                block = _proof_in_answer(candidate['proof']) if for_answer else candidate['proof']
                if review_comparison_text(block) == comparison:
                    equivalent.append(record)
    return exact, equivalent


def _one_claim_review(root, matches, *, answer=None):
    _require(len(matches) == 1, 'assessment-required', 'Final block must match exactly one recorded claim review of its original proof')
    record = matches[0]
    candidate = record.candidate
    return _verify_claim_review(root, record, candidate['contract'], candidate['proof'],
                                candidate['verified_at'], answer=answer)


def lookup_current_response(source, text, *, transaction=None):
    """Authenticate the delivered draft and the original sources of its review."""
    core, root, owner = _coordinates(source)
    with core._read_connection(root, transaction) as connection:
        if not looks_like_evidence_claim(text):
            if connection is None:
                raise ResponseReviewNotRecorded()
            selection = core.read_response_selection(root=root, **owner, transaction=connection)
            return _lookup_registered_review(source, root, owner, connection, text, selection)
        _require(connection is not None, 'assessment-required', 'Owning claim review is unavailable')
        state, route = core.read_response_context(root=root, **owner, transaction=connection)
        return _lookup_completion_response(root, owner, connection, text, state, route)


def _lookup_completion_response(root, owner, connection, text, state, route):
    matches, draft, reviewed = _completion_draft(root, owner, connection, text, state, route)
    if reviewed is None:
        # Live callers can diagnose the proof's source even before the model reviews an answer.
        _one_claim_review(root, matches)
        raise CompletionAssessmentError('response-assessment-required', 'Complete response text needs its own review.')
    return _one_claim_review(root, matches, answer=(reviewed, draft, text))


def _completion_draft(root, owner, connection, text, state, route):
    exact, equivalent = _matching_proof_reviews(owner, connection, _proof_in_answer(text), state, route,
                                                for_answer=True)
    proofs = exact + equivalent
    _require(proofs, 'assessment-required', 'No recorded claim review matches the original proof')
    _require(connection.execute("SELECT 1 FROM sqlite_master WHERE name='core_completion_responses'").fetchone(),
             'response-assessment-required', 'The response model must review this complete response and record its judgment')
    # Select by complete original text before applying presentation equivalence.
    # The same proof can back several answers, including opposite whole-answer judgments.
    rows = connection.execute('''SELECT r.reference, c.reference, c.payload_json
        FROM core_completion_responses r
        LEFT JOIN core_completion_candidates c ON c.reference=json_extract(r.payload_json, '$.candidate_reference')
        WHERE json_extract(r.payload_json, '$.assessment_reference') IN (SELECT value FROM json_each(?))''',
        (json.dumps([record.reference for record in proofs]),))
    originals, alternatives, compared_refs = [], [], []
    comparison = review_comparison_text(text)
    for reference, candidate_ref, payload in rows:
        _require(payload is not None, 'assessment-required', 'Referenced review record is unavailable')
        candidate = _authenticated_record(candidate_ref, payload)
        binding = candidate['response_binding']
        if binding.get('purpose') == 'explanation' or candidate['input_event_id'] != route['input_event_id']:
            continue
        compared_refs.append(candidate_ref)
        draft = binding['text']
        if draft == text:
            originals.append((reference, candidate))
        elif review_comparison_text(draft) == comparison:
            alternatives.append((reference, candidate))
    matches = exact or equivalent
    reviews = originals or alternatives
    if not originals and len(alternatives) == 1:
        # The proof search covers selected contracts only. Check for an exact draft
        # of other work on this input before allowing presentation differences.
        context = _response_review_context(route)
        for _, candidate_ref, payload in _input_review_candidates(
                connection, root, owner, route['input_event_id'], compared_refs=compared_refs):
            candidate = _authenticated_record(candidate_ref, payload)
            if candidate['response_binding']['text'] == text and not _same_review_selection(candidate, context, state):
                raise CompletionAssessmentError('response-assessment-required',
                    'The exact answer was reviewed for a different selection on this input.')
    if len(reviews) == 1:
        candidate = reviews[0][1]
        # A transport conversion can make another answer's proof byte-identical.
        # Do not splice a different field layout into the reviewed prose.
        if originals or candidate['response_binding']['text'].replace('\r\n', '\n') == text.replace('\r\n', '\n'):
            matches = [record for record in proofs if record.candidate['proof'] == candidate['proof']]
    _require(len(matches) == 1, 'assessment-required', 'Final block must match one recorded claim review.')
    if len(reviews) != 1:
        return matches, None, None
    reference, candidate = reviews[0]
    reviewed = _stored(connection, 'core_completion_responses', reference)
    _require(reviewed['assessment_reference'] == matches[0].reference and candidate['intent_root'] == str(root)
             and reviewed['candidate_reference'] == json_digest(candidate), 'response-assessment-required',
             'The answer refers to a different claim review.')
    return matches, candidate, reviewed


def recorded_answer_review(root, owner, connection, selection, text, *, completion):
    # Stop reports only reviews attached to this input. A proof from another turn cannot supply one.
    rows = _registered_drafts(root, owner, connection, text, selection, completion=completion)
    return _recorded_review(connection, rows, text, completion=completion)


def _check_proof_binding(reviewed, candidate, original, assessment_reference, text):
    _require(reviewed['assessment_reference'] == assessment_reference, 'response-assessment-required',
             'The matching answer was reviewed with a different proof. Review the complete delivered answer.')
    response = candidate.get('response_binding')
    _require(response == reviewed['response_binding']
        and review_comparison_text(response['text']) == review_comparison_text(text)
        and _contract_view(candidate['contract']) == _contract_view(original['contract'])
        and candidate['proof'] == original['proof']
        and candidate['verified_at'] == original['verified_at']
        and _same_sources(candidate['sources'], original['sources']),
        'response-unbound', 'Reviewed response differs from its original proof and observations')


def _assessed_bindings(assessment, contract, proof, verified_at):
    _require(isinstance(assessment, VerifiedAssessment) and assessment._seal is _SEAL,
             'assessment-required', 'Only authenticated claim reviews can establish coverage')
    candidate = assessment.candidate
    _require(_contract_view(candidate['contract']) == _contract_view(contract) and candidate['proof'] == proof
        and candidate['proof_digest'] == text_digest(proof) and candidate['verified_at'] == verified_at,
        'assessment-invalid', 'Assessment does not bind these canonical conditions, proof and original time')
    judgments = {j['binding_id']: j for j in assessment.judgments}
    return [(b, dict(judgments[b['binding_id']], verdict='unavailable')
             if set(judgments[b['binding_id']]['source_ids']) & assessment.source_issues.keys()
             else judgments[b['binding_id']]) for b in candidate['bindings']]


def assessment_coverage(assessment, contract, proof, verified_at):
    """Pure provenance gate: all submitted claims for a criterion must be supported."""
    supported, rejected = set(), set()
    declared = set(parse_original_completion_evidence(proof, allow_partial=True, allow_failed_completion=True)['criterion_ids'])
    for binding, judgment in _assessed_bindings(assessment, contract, proof, verified_at):
        row = binding['criterion']; key = (row['work_unit_id'], row['contract_revision'], row['id'])
        (supported if judgment['verdict'] == 'supported' and binding['declared_verdict'] == 'pass' and row['id'] in declared
         else rejected).add(key)
    return supported - rejected


def read_review_claims(source, candidate_reference, claim_indices):
    """Retrieve explicitly selected original claims, bound to their Core owner."""
    core, root, owner = _coordinates(source)
    _require(isinstance(claim_indices, list) and bool(claim_indices)
        and all(type(i) is int and i >= 0 for i in claim_indices)
        and len(claim_indices) == len(set(claim_indices)), 'assessment-invalid', 'Select exact original claim indices')
    with core._read_connection(root) as connection:
        candidate = _stored(connection, 'core_completion_candidates', candidate_reference)
        original_owner = candidate.get('owner') or candidate.get('contract', {}).get('owner')
        _require(candidate.get('intent_root') == str(root) and original_owner == owner,
            'owner-mismatch', 'Original claims belong to another owner')
        bindings = [b for b in candidate['bindings'] if b['claim_index'] in claim_indices]
        _require({b['claim_index'] for b in bindings} == set(claim_indices),
            'assessment-invalid', 'Selected original claims are unavailable')
    return bindings


def review_receipt(result):
    """Return review coordinates to the caller without echoing its original inputs."""
    receipt = {k: result[k] for k in ('status', 'reply_key', 'candidate_reference', 'response_reference',
        'assessment_reference', 'verified_at', 'issues', 'reason') if k in result}
    if 'bindings' in result:
        receipt['bindings'] = []
        for binding in result['bindings']:
            row = {k: binding[k] for k in ('binding_id', 'claim_index', 'start', 'end') if k in binding}
            if 'criterion' in binding:
                row['criterion'] = {k: binding['criterion'][k]
                    for k in ('id', 'work_unit_id', 'contract_revision') if k in binding['criterion']}
            receipt['bindings'].append(row)
    if 'sources' in result:
        receipt['sources'] = [{k: row[k] for k in ('source_id', 'locator', 'digest') if k in row}
                              for row in result['sources']]
    if 'response_binding' in result:
        receipt['response_binding'] = {k: v for k, v in result['response_binding'].items() if k != 'text'}
    if 'context_use_judgments' in result:
        receipt['context_use_judgments'] = {k: result['context_use_judgments'][k]
            for k in ('status', 'references', 'judgment_count') if k in result['context_use_judgments']}
    return receipt


def main():
    from fresh_agent_session import write_utf8

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    replies = commands.add_parser('list-replies')
    replies.add_argument('--input-event-id', required=True)
    reply = commands.add_parser('read-reply')
    reply.add_argument('--reply-key', required=True)
    reply.add_argument('--without-text', action='store_true')
    traces = commands.add_parser('trace-replies', help='Read archived request and reply evidence')
    traces.add_argument('--reply-key')
    traces.add_argument('--include-parent', action='store_true', help='Include inputs observed on the sending turn')
    traces.add_argument('--jsonl', action='store_true', help='Export one trace per line')
    capture = commands.add_parser('capture-delegation', help='Archive one identified native delegation')
    capture.add_argument('--turn-id', required=True)
    capture.add_argument('--reply-key', help='Check a pending Stop against a late native final message')
    response_prepare = commands.add_parser('prepare-response')
    response_prepare.add_argument('--reply-key', required=True)
    response_prepare.add_argument('--source', action='append', default=[])
    response_prepare.add_argument('--claim-span', action='append', metavar='START:END')
    response_prepare.add_argument('--verified-at')
    response_prepare.add_argument('--work-unit-id')
    response_record = commands.add_parser('record-response')
    response_record.add_argument('--candidate', required=True)
    response_record.add_argument('--judgment-file', required=True)
    response_record.add_argument('--context-use-judgments-json')
    response_record.add_argument('--expected-input-event-id')
    claims_read = commands.add_parser('read-claims')
    claims_read.add_argument('--candidate', required=True)
    claims_read.add_argument('--index', type=int, action='append', required=True)
    args = parser.parse_args()
    try:
        if args.action == 'list-replies':
            core, root, owner = _coordinates(os.environ)
            result = core.replies_for_input(root=root, **owner, input_event_id=args.input_event_id)
        elif args.action == 'capture-delegation':
            from codex_delegation import capture_named
            core, root, owner = _coordinates(os.environ)
            result = capture_named(os.environ, core, root, **owner, turn=args.turn_id, key=args.reply_key)
        elif args.action == 'trace-replies':
            core, root, owner = _coordinates(os.environ)
            result = core.reply_traces(root=root, **owner, reply_key=args.reply_key, include_parent=args.include_parent)
            if args.jsonl:
                for row in result:
                    write_utf8(sys.stdout, json.dumps(row, ensure_ascii=False) + '\n')
                return 0
        elif args.action == 'read-reply':
            result = read_reply(os.environ, args.reply_key, include_text=not args.without_text)
        elif args.action == 'read-claims':
            result = read_review_claims(os.environ, args.candidate, args.index)
        elif args.action == 'prepare-response':
            result = prepare_reply_review(os.environ, args.reply_key, source_paths=args.source,
                verified_at=args.verified_at, work_unit_id=args.work_unit_id,
                claim_spans=[tuple(map(int, span.split(':'))) for span in args.claim_span or []])
        else:
            result = record_response_review(os.environ, args.candidate,
                json.loads(Path(args.judgment_file).read_text(encoding='utf-8')),
                context_use_judgments=json.loads(args.context_use_judgments_json)
                    if args.context_use_judgments_json is not None else None,
                expected_input_event_id=args.expected_input_event_id)
        output = result if args.action != 'record-response' else review_receipt(result)
        write_utf8(sys.stdout, json.dumps(output, ensure_ascii=False) + '\n')
    except (CompletionAssessmentError, ValueError, OSError, sqlite3.Error) as exc:
        error = dict(status='unavailable', reason=getattr(exc, 'reason', 'assessment-unavailable'), detail=str(exc))
        write_utf8(sys.stdout, json.dumps(error) + '\n')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

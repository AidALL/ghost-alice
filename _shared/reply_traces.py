"""Store host evidence separately from Core's explicit answer links."""
import json


def capture(db, platform, session, origin, digest):
    """Scope an adapter's stable event identity to the receiver. Conflicts never move an old request."""
    evidence = dict(origin)
    observed = []
    for request in evidence.pop('requests'):
        event = request['event_id']
        identity = (platform, session, event)
        fingerprint = digest(request)
        prior = db.execute("""SELECT request_digest FROM core_delegations
            WHERE platform=? AND session_id=? AND event_id=?""", identity).fetchone()
        if prior is None:
            db.execute('INSERT INTO core_delegations VALUES (?,?,?,?,?,?)',
                       (*identity, request['turn_id'], json.dumps(request, ensure_ascii=False), fingerprint))
        elif prior[0] != fingerprint:
            evidence.update(kind='unknown', status='event-id-conflict')
            continue
        observed.append(event)
    evidence['observed'] = observed
    return evidence


def replay(db, platform, session, evidence, body_digest, input_event_id):
    """Return the original address only when the host final event and its evidence agree."""
    final = evidence['reply_event_id']
    if not final:
        return None
    previous = db.execute("""SELECT o.reply_key,o.origin_json,t.body_digest
        FROM core_reply_origins o JOIN core_reply_texts t USING(platform,session_id,reply_key)
        WHERE o.platform=? AND o.session_id=? AND o.reply_event_id=?""", (platform, session, final)).fetchone()
    if previous:
        key, raw, digest = previous
        if json.loads(raw) == evidence and digest == body_digest:
            return key
        evidence.update(reply_event_id=None, kind='unknown', status='event-id-conflict')
    elif evidence['kind'] == 'delegation' and not input_event_id:
        # The host can flush its final message between deliveries. Require the exact request ID,
        # trigger, parent, receiving turn, delivered body and fresh native final proof.
        expected = dict(evidence, kind='unknown', status='final-pending', reply_event_id=None)
        pending = [key for key, raw in db.execute("""SELECT o.reply_key,o.origin_json
            FROM core_reply_origins o JOIN core_reply_texts t USING(platform,session_id,reply_key)
            LEFT JOIN core_reply_links l USING(platform,session_id,reply_key)
            WHERE o.platform=? AND o.session_id=? AND o.confirmed=0 AND t.body_digest=? AND l.reply_key IS NULL
            AND NOT EXISTS (SELECT 1 FROM core_reply_origins c WHERE c.platform=o.platform
                AND c.session_id=o.session_id AND c.reply_key=o.reply_key AND c.confirmed=1)""",
            (platform, session, body_digest)) if json.loads(raw) == expected]
        if len(pending) == 1:
            attach(db, platform, session, pending[0], evidence)
            return pending[0]
    return None


def attach(db, platform, session, key, evidence):
    event = evidence['observed'][0] if evidence['kind'] == 'delegation' else None
    db.execute('INSERT INTO core_reply_origins VALUES (?,?,?,?,?,?,?)',
               (platform, session, key, evidence['reply_event_id'], event, json.dumps(evidence, ensure_ascii=False),
                int(evidence['reply_event_id'] is not None)))


def confirm(db, platform, session, key, evidence):
    """Append a late host confirmation without modifying the original observation or any explicit target."""
    prior = db.execute("""SELECT origin_json FROM core_reply_origins
        WHERE platform=? AND session_id=? AND reply_key=? ORDER BY confirmed DESC LIMIT 1""",
        (platform, session, key)).fetchone()
    if not prior or evidence['kind'] != 'delegation' or not evidence['reply_event_id']:
        raise ValueError('No matching host final for this observation')
    original = json.loads(prior[0])
    if original == evidence:
        return
    if original != dict(evidence, kind='unknown', status='final-pending', reply_event_id=None):
        raise ValueError('The Stop did not observe this pending delegation')
    if db.execute("""SELECT 1 FROM core_reply_origins WHERE platform=? AND session_id=? AND reply_event_id=?""",
                  (platform, session, evidence['reply_event_id'])).fetchone():
        raise ValueError('This native final event already identifies a different Stop')
    attach(db, platform, session, key, evidence)


def _parent(db, platform, request, include_parent, keyed_inputs, read_inputs, cache):
    """A host parent turn can have zero, one or many inputs. None becomes an explicit reply target."""
    session, turn = request['source_session_id'], request['parent_turn_id']
    result = dict(session_id=session, turn_id=turn, status='unavailable', inputs=[])
    if not session or not turn:
        return result
    if not include_parent:
        return dict(result, status='reference-only')
    if session not in cache:
        cache[session] = keyed_inputs(db, platform, session)
    matches = cache[session].get(turn, [])
    if matches:
        inputs = read_inputs(db, platform, session, {event: None for event, _, _ in matches})
        result['inputs'] = [inputs[event] for event, _, _ in matches]
        result['status'] = 'turn-match' if len(matches) == 1 else 'ambiguous'
    return result


def read(db, platform, session, key, include_parent, *, has_origins, read_reply, read_inputs, keyed_inputs, digest):
    query = 'SELECT reply_key FROM core_reply_texts WHERE platform=? AND session_id=?'
    args = (platform, session)
    if key is not None:
        query += ' AND reply_key=?'
        args += (key,)
    rows, cache, seen = [], {}, set()
    for (address,) in db.execute(query + ' ORDER BY rowid', args):
        reply = read_reply(db, platform, session, address)
        row = dict(reply, platform=platform, session_id=session, kind='unknown', status='insufficient-evidence',
                   request=None, observed_requests=[], turn_id=None, parent=None)
        rows.append(row)
        event = reply['input_event_id']
        if event:
            request = read_inputs(db, platform, session, {event: None})[event]
            row.update(kind='direct', status='explicit', request=request)
        if not has_origins:
            continue
        origin = db.execute("""SELECT event_id,origin_json FROM core_reply_origins
            WHERE platform=? AND session_id=? AND reply_key=? ORDER BY confirmed DESC LIMIT 1""",
            (platform, session, address)).fetchone()
        if not origin:
            continue
        target, raw = origin
        evidence = json.loads(raw)
        observed = evidence.pop('observed')
        seen.update(observed)
        row.update(evidence)
        if reply['input_event_id']:
            target = None
            row.update(kind='direct', status='explicit')
        if evidence.get('observed_input_id'):
            source = evidence['observed_input_id']
            row['request'] = read_inputs(db, platform, session, {source: None})[source]
        for event in observed:
            saved = db.execute("""SELECT request_json,request_digest FROM core_delegations
                WHERE platform=? AND session_id=? AND turn_id=? AND event_id=?""",
                (platform, session, row['turn_id'], event)).fetchone()
            if not saved or digest(request := json.loads(saved[0])) != saved[1] or request['event_id'] != event:
                raise ValueError('Stored delegation does not match its source')
            if event == target:
                row['request'] = request
                row['parent'] = _parent(db, platform, request, include_parent, keyed_inputs, read_inputs, cache)
            else:
                request['parent'] = _parent(db, platform, request, include_parent, keyed_inputs, read_inputs, cache)
                row['observed_requests'].append(request)
    if key is not None and not rows:
        raise ValueError('No such reply in this session')
    if key is None and has_origins:
        for event, raw, fingerprint in db.execute("""SELECT event_id,request_json,request_digest
                FROM core_delegations WHERE platform=? AND session_id=? ORDER BY rowid""", (platform, session)):
            if event in seen:
                continue
            request = json.loads(raw)
            if digest(request) != fingerprint or request['event_id'] != event:
                raise ValueError('Stored delegation does not match its source')
            rows.append(dict(platform=platform, session_id=session, kind='delegation', status='no-reply',
                             reply_key=None, input_event_id=None, text=None, turn_id=request['turn_id'],
                             request=request, observed_requests=[],
                             parent=_parent(db, platform, request, include_parent, keyed_inputs, read_inputs, cache)))
    return rows

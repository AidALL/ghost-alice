# Intent Ledger Schema

This reference defines the intent ledger's stored state, mutation bindings, provenance and the Core response projection. Runtime consumers use the public ledger API. Portable JSON supplies explicit import/export data; the session's SQLite database is the primary store at runtime.

## Primary store and transactions

The database is `<ledger_root>/ghost-state.sqlite3`, keyed by exact `(platform, session_id)`. A successful intake or semantic commit advances ledger_revision once and commits the state, input anchor, ordered event and advisory discovery metadata in one SQLite transaction. A writer that joins the same unit of work passes the same explicit transaction connection to Core code; an outer rollback also rolls back completion evidence. Foreign keys bind events to the session, and a connection from another database root is rejected.

Core initializes a new SQLite database with storage version 2 and continues reading and writing an existing version 1 database in its original format. In version 2, `current_criteria` keeps one ordered list per session. An ownerless criterion has a session-local ID and retains its own text and source. A criterion with a work unit and revision points to a value in `criterion_values`. The versioned work-unit definition points to its frozen value independently. Whole-state reads and exports restore the public fields in list order, including legacy field names and stored review metadata. Explicit ownership binding checks the submitted rows and the complete frozen definition before changing any owner.

Revision and input character count are integers from zero through `2**53 - 1`, excluding booleans. The input anchor consists of `ledger_revision`, `latest_input_event_id`, `latest_input_digest` and `latest_input_char_count`. Once any anchor field exists, all four must exist; a partial anchor cannot fall back to historical events. A custom intake observation must match the raw input's digest and exact character count before mutation or pending-audit recovery.

The response model requests portable exports with `--export-to <separate-root>` and must not overwrite original migration inputs. A missing or modified export cannot override an imported database session.

The current state schema is `session-intent-ledger.v2`. Core code also reads v1 state without rewriting it; a subsequent write uses v2 while preserving historical events and their original IDs, digests and bytes. Both `build_input_observation` and `record_turn` accept `raw_input`, with `raw_user_input` retained at those public boundaries for older callers. `record_turn` accepts `recording_path`, with the old `source` keyword retained at that boundary. Omission differs from an explicit `None`; unequal old and new arguments reject the write before mutation. The default recording path is `unspecified`, not a claim about the caller.

## Routing input and selective lookup

`--read-intent` returns the current `routing_keywords`, `routing_summary`, input identity, revision and detail pointers. Keywords select procedures; they do not replace proof. The response model uses `--read-state --pointer /constraints/0` (or another returned pointer) only when that detail is needed. `--expected-input-event-id` and `--expected-revision` reject a stale lookup. Unqualified `--read-state` returns the same compact references as `--read-intent`. Use `--export-to` when a diagnostic that the human user's instructions authorize requires a complete file export; the CLI returns its paths.

The response model identifies the start of the relevant work and the input it is answering. If a boundary is unclear, the model uses `--list-inputs` with the platform and session to locate it. The CLI returns `input_count` and the receipts in order, including those without stored text. Each entry gives the input ID, receipt time, character count and last available summary. Without a session the command lists session IDs and routing summaries for that platform. A summary helps locate a request. It cannot establish its exact wording, who wrote it or what work was done.

The model uses `--read-input INPUT_EVENT_ID` for one known input or `--read-input-range` for a passage. Both require `--session-id`. Within the relevant passage the model excludes an input only when it has the full text and can identify its receipt. A prior answer may have missed a restriction in the same input.

```sh
python3 scripts/session_intent_ledger.py --root "$ROOT" --platform "$PLATFORM" --session-id "$SESSION" \
  --read-input-range after "$A" before "$C"
```

`from` and `through` include the named receipts. The example uses `after` and `before` to exclude A and C. Adjacent receipts have no recorded inputs between them. The CLI rejects the whole request for missing, ambiguous or reversed boundaries. Equal endpoints require `from A through A`.

To read a second passage in the same call, the model can add `--read-input-range after "$C" before "$E"`. Core returns each receipt once in receipt order from one snapshot. For A, X, C, Y, Z, E, the two ranges return X, Y, Z in `inputs` and `[[0,1],[1,3]]` in `input_slices`. Each pair gives the zero-based start and exclusive end of one requested range in command order.

Core compares each stored text with its intake event. A missing text yields `input-text-unavailable` and a mismatch yields `input-text-mismatch`. A range keeps that receipt in place with its reason and no text. A pending receipt from an earlier Claude release has a null ID and `input-identity-pending` until linked. The model does not infer permission from a gap.

The model checks for host truncation warnings and incomplete text. For ranges it also compares the number of entries in `inputs`, including gaps, with `input_count`. If the host omits text, the model requests only unread inputs in narrower ranges or individually. It stops retrying any input it cannot narrow further but still reads later inputs and other requested passages. It withholds only actions that missing instructions could change and continues independent authorized work.

`keywords_input_event_id` identifies the current input that Core code recorded when the response model wrote the keywords, so an unchanged retained keyword is not mistaken for a fresh interpretation. [Canonical intake provenance](#canonical-intake-provenance) defines which input Core code records as current.

## intent-state.json

The Python ledger writer replaces scalar goal/summary fields with the latest semantic delta. A supplied `constraints`, `non_goals`, `open_questions` or `routing_keywords` value replaces that field as a whole, so an empty list clears it. Omitted fields remain unchanged. Owned acceptance criteria merge by `(work_unit_id, contract_revision, id)`; ownerless acceptance criteria merge by stable ID. The decision entries that the response model recorded in the intent ledger merge by stable ID and may supersede prior entries with `supersedes`. Only an entry's `source` records who decided, and Core code does not require it. A `user-said` source is the response model's claim that the human user decided, not proof of that decision. The state is not a transcript.

```json
{
  "schema_version": "session-intent-ledger.v2",
  "platform": "codex",
  "session_id": "abc",
  "created_at": "2026-05-19T00:00:00Z",
  "updated_at": "2026-05-19T00:00:01Z",
  "current_goal": "current goal",
  "constraints": [],
  "non_goals": [],
  "open_questions": [],
  "acceptance_criteria": [{
    "id": "AC1",
    "summary": "verifiable acceptance criterion",
    "source": "user-said",
    "selectable": true
  }],
  "decisions": [],
  "conduct_feedback": []
}
```

An acceptance criterion row holds `id`, `summary`, `source`, `selectable` and the owner pair. The row holds no proof; the response review holds the judgments about the criterion. The response model writes a `user-said` source as its claim that the human user directly supplied the criterion. Core code does not check the sender and, when the response model supplies no `selectable` flag, defaults it to true for `user-said`, `previous-tool` and `system-doc`. The flag means the criterion can be selected; it does not prove the human user's approval. When the response model supplies a criterion ID, Core first resolves its exact stored spelling within the supplied work unit and revision, or within the session's ownerless conditions when both are absent. For a new row, Core stores an explicitly supplied ID exactly if it is a valid canonical identifier and rejects the entire write otherwise. Only omission of the ID lets Core derive one from the summary. An update rewrites the addressed row's summary, source and selection flag. Other rows retain their order, original flag spelling and legacy fields. A changed summary or source makes a route that selected the earlier definition stale.

## Conduct and consumer snapshots

The `consumer_snapshot` result's `schema_version` identifies this consumer projection, not the schema stored in the input. The projection can retain legacy field names in nested records; readers apply the existing compatibility aliases. Calling `consumer_snapshot` does not migrate or rewrite the input state.

A conduct entry contains ID, summary, failure_pattern, corrective_rule, source, status (`open | encoded`) and occurrence_count. Summary supplies the readable lesson when the split failure/correction fields are absent. A supported repeated same-ID correction increments the count; status-only updates do not. Encoded means the lesson is reflected in a gate skill or memory that the human user approved, not that the original task is complete.

Optional pattern_class groups recurring failures across differently named entries:

`redundant-verification | missed-reverification | wrong-copy-evidence | unsupported-claim | restatement-loop | unrequested-content | under-delivery | unnecessary-reapproval | scope-widening | scope-narrowing | premise-mismatch-without-stop | governance-record-error | domain-rule`.

An update omitting pattern_class preserves the stored class. A new entry, new correction content or an occurrence update requires an explicit supported source. A missing, empty or unsupported source rejects the entire write with the allowed values. An update that supplies only an existing ID, status or pattern_class preserves the stored source, correction content and occurrence count; it cannot create an entry. An explicitly supplied source is validated even in a status or classification update. An unsupported class also rejects the entire write; an absent class stays unclassified. Stored entries are not revalidated. The ledger preserves the supplied source label and supports the legacy labels `user-explicit` and `inferred`; consumers read these as `user-said` and `interpreted-as`. Skill-evolution reports missing or blank legacy sources as `unknown` without rewriting the stored entries or treating `unknown` as a supported write source. A source label does not establish provenance: the response model follows the correction evidence and confirmation rules in `../SKILL.md`.

The legacy source label `user-explicit` is the earlier form of the response model's `user-said` claim that the human user directly supplied the item; the label is not proof that the human user spoke.

`consumer_snapshot` returns detached active non-superseded decision objects, latest_scope or {} when absent/malformed, and decision_count. It returns the current constraints and non-goals. List-field updates follow [intent-state.json](#intent-statejson). The response model must reconcile these facts with human instructions; scope presence, timestamps, selectable flags and previous edits do not independently establish authorization or restriction chronology.

Snapshots also expose persisted platform, session_id, ledger_revision and latest_input_event_id from the same read. Missing metadata is null rather than invented. An explicitly persisted empty input ID means no input was observed in that state. A read-only snapshot is not an authorization check; writers validate bindings.

## Events and discovery

The database event table is append-only and available through `--read-events` and explicit intent-events.jsonl export.

An event accompanying raw input is `input-observed` and contains event_id equal to the observation's input_event_id plus input_digest. Readers also recognize the historical `user-input-observed` event without changing its original ID or contents. A delta that the response model submits without raw input is `intent-updated`: it references the input_event_id without creating/displacing an input event. API-written events include ledger_revision and unique mutation_id; older imported events without them remain readable. The event's `recording_path` names the invocation path, such as `hook` or `cli`, not the sender. When reading a historical event, the response model reads its top-level `source` as that path; `agent` means the path was unspecified. If both path fields disagree, it reports that conflict without attributing the event to a human. Criterion, decision and conduct-entry `source` fields retain their separate meanings. Claude Code intake appends native-input-staged, native-input-resolved, native-input-superseded with its cause, native-input-waiting once per blocking input and cause, and native-input-notice once per session and cause; none stores input text.

The Python ledger writer derives semantic_changes as before/after digests of normalized state for goals, summaries, constraints, non-goals, questions, acceptance criteria, decisions, feedback and scope. Nested allowlists retain only defined keys; scope retains allowed, prohibited, non_goals, constraints and stop_conditions. The response model writes the items in `latest_scope.allowed` and `latest_scope.prohibited`; the record does not establish whether an allowed item came from the human user or whether a prohibited item is the human user's prohibition, a project instruction or the response model's self-declared narrower limit. Core code retains a source field only when the response model supplied one, without requiring or checking it; the history projection keeps only an item's ID and summary. Accessory fields, raw prompts and tool output are excluded. Callers still must provide compressed summaries: the parser cannot detect a raw quotation disguised as a valid summary. It does not reconstruct historical digest-only dialogue or invent chronology.

When the v2 ledger writes a changed list of current criteria, the move verifier uses the existing `semantic_changes.acceptance_criteria` digests if they cover the exact ordered rows. For an ownership binding or rows with legacy field spellings or accessory data outside that projection, the writer records the exact before and after digests in `criterion_rows_change` on the same event when needed. After a folder move, the verifier follows the same session’s later events from the old digest to the destination’s current digest. For work-unit revisions, it reads the submitted flags from authenticated registrations after the copy and checks that the original revision and its other fields survived. A difference the retained history cannot establish keeps the old folder in place.

The shared pointer `current-session.json` is advisory:

```json
{
  "schema_version": "session-intent-current.v1",
  "platform": "codex",
  "session_id": "abc",
  "state_path": ".tmp/session-intent/codex/abc/intent-state.json",
  "updated_at": "2026-05-19T00:00:01Z"
}
```

Read-only consumers may use it for discovery. Writers use the exact session metadata or the session that the host reports, never this shared pointer. SQLite discovery metadata commits with state; the pointer itself is not write authority.

## Session metadata from the hooks

The session-start hook delivers the session metadata in its fixed form, which identifies the session and holds no input ID. The host repeats session start after resume, clear, compaction and fork, so one current copy stays in model input. The hook records the digest of that session metadata for the session in `session-checks.sqlite3` under the ledger root. While the recorded digest matches the current session metadata, the input hook records each input and adds nothing to model input. A code update that builds the same session metadata therefore adds nothing. When the record holds another digest, the input hook delivers the current session metadata once and updates the record. An input never creates the store or a record, because only a session whose start hook runs gets the session metadata back after compaction. When the session has no record, or the update fails, the input hook supplies the session metadata in its per-input form, described below, with that input.

```json
{
  "schema_version": "session-intent-session-receipt.v1",
  "ledger_root": "/absolute/ledger-root",
  "platform": "codex",
  "session_id": "abc",
  "state_path": "/absolute/ledger-root/codex/abc/intent-state.json"
}
```

Codex intake commits the canonical digest observation directly. Without delivered session metadata, it places the session metadata JSON in hookSpecificOutput.additionalContext with hookEventName `UserPromptSubmit`, the host's prompt-submit event name, which does not show who sent the prompt. It also supplies systemMessage for display and equivalent text output. Claude Code intake stages the input until the trusted actor reconciliation in [Canonical intake provenance](#canonical-intake-provenance) resolves it, and unresolved staging supplies no canonical session metadata. The hook runner preserves machine JSON and model input at every visibility level. A log of intended output does not prove model delivery. The upstream Codex output contract is the [Codex hooks reference](https://learn.chatgpt.com/docs/hooks#userpromptsubmit).

```json
{
  "schema_version": "session-intent-observation-receipt.v1",
  "intake_status": "observed",
  "ledger_root": "/absolute/ledger-root",
  "platform": "codex",
  "session_id": "abc",
  "state_path": "/absolute/ledger-root/codex/abc/intent-state.json",
  "input_event_id": "sha256:..."
}
```

Both forms of the session metadata carry `context_selection` when the session runs through the context gateway: the session-start hook adds it to the fixed form, and the input hook adds it to the per-input form it supplies when the session has no start record or the record update fails. The field holds `native_provider` (the gateway's provider name), `procedure` (the absolute path of the installed `_shared/context_lifecycle.md`) and `native_dir` (the host's configuration directory: the Claude Code directory the gateway records, or the Codex home). It is provider metadata: it grants no permission and does not show that a selection was applied.

All canonical `ledger_root`, `platform`, `session_id` and path fields and the event ID come from the same successful observation, without rereading the shared pointer. Pending Claude Code session metadata carries `ledger_root`, `platform` and `session_id` without an input_event_id; after the hook runner's reconciliation, --read-intent supplies input_event_id for subsequent expected-input comparisons. The session metadata has no raw or semantic body and is not a separately persisted ledger file. Empty-input or degraded paths emit no session metadata.

Semantic writers pass `ledger_root`, `platform` and `session_id` from the session metadata and the canonical input-event ID used for the decision, obtained directly from observed session metadata or from the authoritative state after trusted Claude Code reconciliation. A new ID cannot be substituted onto an old judgment. Codex mutation binds to the host's CODEX_THREAD_ID, then GHOST_ALICE_SESSION_ID when the host reports no session; a conflict fails before a write. Without either binding, the caller explicitly selects session-id. Hook intake uses payload then environment identity and degrades when both are absent.

Explicit historical read-only snapshots and the library's explicit-session record_turn remain available for adapters/offline inspection. The guard prevents accidental session mixing; it is not a sandbox against a process that can change its environment or write storage directly. The session metadata proves no semantic update. The response model reports a write failure instead of changing root, identity or permissions to bypass it.

## Mutation Contract and Recovery

Core Python APIs expose record_turn, bind_legacy_acceptance_criteria and record_response_route. Each validates canonical identity, opens an immediate SQLite transaction, compares expected input and writes state plus audit event. Semantic writers optionally compare an expected revision; legacy binding requires one. Unsafe IDs fail rather than being sanitized into a different identity.

The .sqlite-authority.json cutover marker is written before the first semantic commit. A lost database requires explicit restoration; corrupt/unsupported databases fail closed instead of reactivating stale JSON.

`record_turn(..., expected_input_event_id=input_event_id, expected_revision=revision)`, with the `input_event_id` that `--read-intent` returns, requires the expected event when an observed input is active. Digest-only new-input observation creates an anchor and is exempt from that comparison. Attaching a semantic delta to raw input does not bypass it. Independent additions for the same input can serialize without sharing a revision; a whole-snapshot decision uses expected_revision.

`storage_transaction(root)` yields an operation-local connection. Nested calls receive that connection; only its owner commits/rolls back. Savepoints prevent a caught nested error from committing half a mutation. SQLite uses WAL, foreign keys, FULL synchronization and a ten-second contention wait, which is not a task-duration limit. Independent roots use independent databases. Repeated unversioned identical deltas carry no exactly-once guarantee.

Migration validates and atomically imports normalized JSON state plus ordered events, reconciling a pending audit event once. It preserves source files and records hashes. Reimport returns existing database state; corrupt sources create no partial session. Whoever runs the migration (the human user, the response model or a script) quiesces source writers before migration and uses database writers afterward. Copying JSON over SQLite is not recovery.

`read_session_state(..., recover_audit=False)` and `--read-state` are read-only; they do not reconcile staged input with the transcript. Unimported JSON preserves missing metadata and pending markers instead of manufacturing intake proof. recover_audit=True explicitly imports/reconciles validated JSON. read_session_events returns the intent ledger events in stored order; list_session_states includes database and unimported JSON identities. consumer_snapshot resolves compatibility paths through the intent ledger API. Callers report API failures rather than returning a false successful empty snapshot.

Whoever runs the live backup (the human user, the response model or a script) uses SQLite backup or a quiescent consistent copy with journal state. Copying only a live main file may omit WAL commits. JSON exports are inspection artifacts, not transactional backups. Stored summaries do not prevent tampering by a process with write access.

## Core Response Projection

The response model applies task-router to form the current semantic route candidate, then invokes Core code's response_route.py through a host tool. That Python code validates and persists the candidate. The response model also follows session-intent-analyzer to record acceptance criteria and whether they can be selected; the ledger writer persists them. Intake hooks do not infer current selection from a backlog.

A newly recorded input or an SDK-started turn marks the retained route stale and preserves stable work units. Missing projection is an explicit absence, not denial of bootstrap or intake. Consumers read the ready projection for current selection and the origin ledger for the current acceptance criteria; an export or registry entry replaces neither.

An answer without a completion or partial completion block retains continuing selected work without a new completion submission. When the human user has requested an authenticated review of such an answer, the recorded review binds that exact text, and Core code's Stop script compares the answer with that record. The response model explicitly routes and verifies new completion claims under verification-before-completion.

A direct answer or a confirmation question follows the common contract without ledger access or route registration by the response model. Hook observation still stales the prior projection, and semantic persistence waits for the next normal route within the work that the human user's instructions authorize. These restrictions do not prohibit repair of Core code records that the human user's instructions authorize on a normal route.

The work_units registry freezes contracts by `(work_unit_id, contract_revision)`. Revision is an integer from one through `2**53 - 1`, excluding booleans. Each unit declares kind execution/nonexecution, boolean selectable and exact owner platform/session. Stored acceptance criteria freeze ID, summary and source. Same-revision kind, owner or definition changes fail; a newer revision is required. When the human user's authorization changes, the response model writes the changed work unit's `selectable` flag in its next route candidate; the flag itself does not prove that authorization. Selection cannot revive an older revision.

Each owned acceptance criterion carries both work_unit_id and contract_revision; a partial/malformed pair rejects the delta. Ownerless rows cannot enter ready selection or inherit ownership from a matching local ID.

```json
{
  "schema_version": "response-route.v2",
  "routing_surface": {
    "response_mode": "normal",
    "boundary_contract": "required",
    "reason": "continuing authorized work"
  },
  "work_units": [{
    "work_unit_id": "repair", "contract_revision": 1,
    "kind": "execution", "selectable": true,
    "owner": {"platform": "codex", "session_id": "abc"}
  }],
  "selected_work_unit_ids": ["repair"],
  "selected_criteria": [{
    "work_unit_id": "repair", "contract_revision": 1, "criterion_id": "AC1"
  }]
}
```

The routing_surface requires response_mode (`normal`) and boundary_contract (`required | n/a`). The optional reason is a compressed nonempty summary of at most 500 characters. Unknown fields/schema/enums, malformed supplied values, duplicate references, inconsistent owners, selection of a unit or criterion with selectable false and unbound references raise RouteSchemaError with code route-schema. The optional reason does not relax the binding to the current input that Core code recorded, boundary reference, owner, selectable flag or acceptance criterion and source validation.

Selection covers only this response and may be empty. Unselected execution units may remain without activating work. An invalid route does not exempt an actual completion or partial completion claim from proof.

When the response model registers a route, Core code requires at least one selectable criterion in the specified revision of each selected execution unit. The writer returns `ready`, the session and input IDs, the `boundary_ref` and the committed event's `registration_sequence`. Storage version 2 links the event to the submitted work-unit revisions and ordered selections in `route_units` and `route_criteria`. The reader resolves each selected criterion's summary and source through its frozen definition. The public criterion carries both its local `id` and the matching `criterion_id`.

For the current input, Core evaluates every selected execution unit and every selected criterion in one database snapshot. When a reviewed answer still matches its recorded text, selection, judgments and source bytes, Stop names the withdrawn criterion only if restoring it would resolve every eligibility failure. This applies to ordinary explanations and to answers containing a completion or partial-completion block. A stale registration cannot support a completion claim. Stop distinguishes a stale registration for this input from an input with no registration.

When a caller reads the stored route, Core code checks the stored fields and references. Malformed records return `route-schema`. For a valid record Core code returns the stored selection with `current_input_event_id`. It marks the returned route `stale` if the input changed, a selected criterion disappeared or its summary, source or eligibility changed, or a selected execution unit no longer has any selectable criterion in its recorded revision. Reading leaves the original registration intact.

Core code writes `response-route.v2` and reads stored v1 routes at the existing route boundaries. It reads legacy `admitted` as `selectable`, `continuation_feedback` as `declared_remaining_work`, `continuation-feedback.v1` as `declared-remaining-work.v1`, `required_unprocessed` as `items` and `human-stop` as `model-reported-human-stop`. Equal aliases describe one value; conflicting aliases fail the route schema check. For a criterion with both selection keys, both values must be equal booleans. A missing key or an invalid single legacy key keeps the existing source default and sticky-true behavior. Core code authenticates the original stored route or completion candidate before comparing the supported old and new field representations; reading does not rewrite historical records or their digests. A real input, owner, revision or criterion change still prevents reuse of the earlier response review.

### The response model's declared remaining work

When continued work that the human user's instructions authorize needs a later host invocation, the response model declares the remaining work within the already required route registration. The optional `declared_remaining_work` uses this shape:

```json
{
  "schema_version": "declared-remaining-work.v1",
  "control": "active",
  "items": [{
    "criterion_refs": [{"work_unit_id": "repair", "contract_revision": 1, "criterion_id": "AC1"}],
    "reason": "The unresolved comparison still needs the current original evidence.",
    "next_information": "Compare the selected original passage with the changed requirement.",
    "prerequisite": "ready",
    "source_refs": [{"candidate_reference": "<existing Core code candidate reference>", "source_id": "<its original source ID>"}]
  }]
}
```

This is an illustrative declaration, not execution authority. `control` is `active | model-reported-human-stop`; `prerequisite` is `ready | missing`. Each row has nonempty model-supplied `reason` and `next_information`, and nonempty references to selected owned criteria with selectable true. Core code's Stop notice shows each row's `reason` and `next_information` to the human user, so the response model writes them in the human user's language. `model-reported-human-stop` records the response model's report of a human stop instruction; Core code does not authenticate that instruction. Rows cannot overlap. `source_refs` is an explicit list and may be empty when current information needs no original lookup. Absence leaves necessity undeclared; an explicit empty `items` list declares no currently necessary follow-up and does not establish that a selected acceptance criterion holds. A selected acceptance criterion alone establishes no necessity.

The canonical route writer authenticates each `(candidate_reference, source_id)` selector against an existing immutable candidate in the exact owning root and platform/session, verifies its original, and stores only authenticated source-reference metadata. A source ID is local to its candidate. Inline originals remain in their existing Core code record; the declaration copies neither text nor bytes. A fabricated, changed or unavailable original rejects the declaration and rolls back the route transaction. The current input that Core code recorded and the declared boundary continue to bind the normal route.

The reader revalidates the originals referenced by the declaration. When an original fails validation, the reader adds a `declared_remaining_work_issues` entry with pointer `/declared_remaining_work/items/<index>` and issue `source-unverified | source-owner-unbound | source-changed | source-unavailable`. Consumers hold that item and can continue independent work within the human user's instructions. The native registration digest covers the original route metadata, declaration and ordered choices. A legacy event hashes the original stored projection, including its registration-time `ready` status. The reader uses the recorded digest to check the corresponding representation. The returned sequence, current input ID, eligibility changes and source-check diagnostics describe the lookup. A later input that Core records as current stales the route and its declaration together.

Core code records this authenticated current declaration and schedules none of the work it names. The declaration carries each whole necessity row with its frozen boundary, allowed surfaces, dependencies and current prerequisite; recording it proves neither that the work was requested nor that it ran.

### APIs and CLI

```python
record_response_route(root, platform, session_id, expected_input_event_id,
                      candidate, boundary_ref, *, transaction=None)
read_response_route(root, platform, session_id, *,
                    expected_input_event_id=None, transaction=None)
read_response_route_at(root, platform, session_id, registration_sequence, *, transaction=None)
bind_legacy_acceptance_criteria(*, root, platform, session_id, work_unit_id,
                                contract_revision, expected_input_event_id,
                                expected_revision, expected_criteria,
                                transaction=None)
```

The route writer compares the current input that Core code recorded and atomically writes the registry, selection, latest registration reference, revision and `response-route-recorded` event. A missing or stale input binding raises `route-binding`. The public event reader returns the digest and selected identities. The native registration digest covers the original input, route metadata and ordered selection reconstructed at that event.

Use `--read` to read the latest selection and its current eligibility. The result's `registration_sequence` is null when the event for a legacy route cannot be identified uniquely. Use `--read --registration-sequence N` with the original root, platform and session to read the input, work units and criteria selected at positive event sequence N. This read checks the stored digest for native registrations and returns the recorded selection even after another registration, a new input or a withdrawal. It makes no current eligibility judgment. For an explicitly requested sequence, a missing event returns `registration-not-found` and a different kind of event returns `not-registration`. When the session’s stored latest reference points to a missing event or to another event kind, `--read` returns `route-schema`. A damaged native registration also returns `route-schema`. A legacy event can supply only part of the original registration. The reader marks unavailable fields and reports whether it could verify the digest.

The reader uses only the canonical SQLite row, returning None without storage creation when absent; it does not read compatibility JSON for routes. Consumers pass one storage_transaction connection to route and origin-state reads for an atomic snapshot. Nested writes retain savepoint/outer rollback behavior.

`ledger-root-unavailable` means the caller supplied no exact absolute ledger root; it does not report a judgment about the human user's authorization. In an older failure report, `authority-unavailable` names this same missing-root condition. Reading that report does not require a new parser or rewriting the historical error.

The CLI is `_shared/response_route.py --root <ledger_root> --platform <platform> --session-id <session_id> --expected-input-event-id <input_event_id> --boundary-ref <boundary-id> --candidate-json <candidate-json>`, where `<input_event_id>` is the `input_event_id` that `scripts/session_intent_ledger.py --read-intent` returns. Use --read instead of mutation arguments for inspection. Explicit identity is required; mutation rejects an identity that conflicts with the session that the host reports, while reads may target explicit history. Success returns JSON; a typed error returns {error, message} on stderr with nonzero exit. The response model interprets a stale/schema failure and repairs the affected binding, rather than fabricating a ready result.

### Canonical intake provenance

`canonical_intakes` links a platform and session to the current input's ID, digest, character count and event sequence. A foreign key points to the intake event. On both Codex and Claude Code the input hook records a nonempty prompt on receipt. Core stores the text in `core_input_texts` under the platform, session and input ID, linked to that event's sequence. Neither receipt nor a host role proves who sent the input.

On Claude Code, `stage_native_input` records the input and queues a transcript lookup in one transaction. The queue entry and `native-input-staged` event refer to the existing input ID. The hook runner can include that ID in a `UserPromptSubmit` system message so the adapter can find the corresponding transcript row.

Before a bound Claude Code `PreToolUse` or `Stop` hook runs, `reconcile_native_inputs` asks the adapter to locate each queued input. The adapter follows the ID line's parent rows to a matching prompt in that session. Equal text alone cannot identify the row. A legacy entry without an input ID uses the host prompt ID and excludes rows an ID line could identify. Core can record that legacy input at reconciliation even when no matching text is available to store.

Core records `native-input-resolved` with the location and link key of a matching row. For an SDK input Core also records the context source in `core_context_intakes`. If a row is missing, ambiguous or unavailable, Core records `native-input-unlocated` only when it locates a later queued input. Otherwise the queue waits. A read error also leaves the lookup pending. These row lookups do not record an already received input again. If reconciliation raises an exception, the runner reports the failure and continues the hook. Core records the first failure and changes of error type as events and keeps the count and timestamps in session state when writable.

Session metadata without canonical provenance can register without another observation only when its event, digest, count and owner match canonical audit evidence. Intake from the host supplies an authoritative sequence boundary. Without one, import sources must match SQLite legacy_migrations hashes; Core Python code reconstructs and compares the exact imported audit prefix, including a pending event, and requires the current observation after that prefix. Those hashes attest import provenance, not current authority for a route or an acceptance criterion.

Registration persists the canonical record atomically. Missing/changed sources without that trusted sequence boundary remain unresolved and cause binding error. Whoever runs the provenance restore (the human user, the response model or a script) restores the required provenance evidence and must not fabricate input. Import clears copied projection stamps and stales routes.

### Guarded legacy ownership

For selectable ownerless criteria matching an existing current owner's latest frozen execution contract, the response model following the selected procedure reads complete criterion rows and ledger revision. It passes --bind-legacy-criteria-json containing only work_unit_id, contract_revision and exact expected_criteria snapshots, plus --expected-revision and the current route candidate and session metadata.

Core Python code requires canonical intake, exact revision, the selectable same-session execution unit at its latest revision and exact frozen definitions. It compares full row snapshots with type-sensitive values and rejects ambiguous rows, partial ownership or collisions. It adds only the owner pair, preserving order, definition and the selectable flag, and writes the ownership audit event.

The CLI binds rows and registers the route in one transaction; either failure rolls back both. Library callers pass the same storage_transaction connection to obtain that boundary. The response model must not resubmit rows through the semantic writer, which creates distinct owned entries. Binding creates no acceptance criteria and does not change whether they can be selected and does not mark completion.

## Forbidden persistence

For intake events and intent-state fields, callers store only compressed semantic summaries and defined audit metadata. They must not copy raw user prompts, system/developer instructions, tool output, credentials/tokens/API keys/private keys or external fetch bodies into those records. The same SQLite database also contains separate `core_completion_candidates`, `core_completion_assessments` and `core_completion_responses` tables. The completion-assessment API stores the response model's answer draft, authenticated original-source references and review judgments there, as specified by the installed verification-before-completion response-review procedure. Original-source references are not intent summaries; sharing a database does not give the two record types the same content contract.

Current `conduct_feedback` contains open corrections only. Setting a correction to `encoded` removes its prose from current state and records its ID in `retired_feedback_ids`. Semantic-change audit entries retain field names and before/after digests, not additional copies of current or prior values. Authority-bearing constraints, owned acceptance criteria and correction links retain their separate contracts.

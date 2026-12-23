# Intent Ledger Schema

This reference defines the intent ledger's stored state, mutation bindings, provenance and the Core response projection. Runtime consumers use the public ledger API. Portable JSON supplies explicit import/export data; the session's SQLite database is the primary store at runtime.

## Contents

- [Primary store and transactions](#primary-store-and-transactions)
- [Routing input and selective lookup](#routing-input-and-selective-lookup)
- [intent-state.json](#intent-statejson)
- [Conduct and consumer snapshots](#conduct-and-consumer-snapshots)
- [Events and discovery](#events-and-discovery)
- [Session metadata from the hooks](#session-metadata-from-the-hooks)
- [Mutation Contract and Recovery](#mutation-contract-and-recovery)
- [Core Response Projection](#core-response-projection)
- [Forbidden persistence](#forbidden-persistence)

## Primary store and transactions

The database is `<ledger_root>/ghost-state.sqlite3`, keyed by exact `(platform, session_id)`. Core increments `ledger_revision` once for each new event it writes to `intent_events`. One call can record both an input and an interpretation update. Core writes the state, input anchor, events and discovery metadata in the same SQLite transaction. The caller that supplies the transaction commits or rolls it back, including any completion evidence written in that transaction. Otherwise Core owns the transaction. Foreign keys bind events to the session, and a connection from another database root is rejected.

Core initializes a new SQLite database with storage version 2 and continues reading and writing an existing version 1 database in its original format. In version 2, `current_criteria` keeps one ordered list per session. An ownerless criterion has a session-local ID and retains its own text and source. A criterion with a work unit and revision points to a value in `criterion_values`. The versioned work-unit definition points to its frozen value independently. Whole-state reads and exports restore the public fields in list order, including legacy field names and stored review metadata. Explicit ownership binding checks the submitted rows and the complete frozen definition before changing any owner.

Revision and input character count are integers from zero through `2**53 - 1`, excluding booleans. The input anchor consists of `ledger_revision`, `latest_input_event_id`, `latest_input_digest` and `latest_input_char_count`. Once any anchor field exists, all four must exist; a partial anchor cannot fall back to historical events. A custom intake observation must match the raw input's digest and exact character count before mutation or pending-audit recovery.

The response model requests portable exports with `--export-to <separate-root>` and must not overwrite original migration inputs. A missing or modified export cannot override an imported database session.

The current state schema is `session-intent-ledger.v2`. Core code also reads v1 state without rewriting it; a subsequent write uses v2 while preserving historical events and their original IDs, digests and bytes. Both `build_input_observation` and `record_turn` accept `raw_input`, with `raw_user_input` retained at those public boundaries for older callers. `record_turn` accepts `recording_path`, with the old `source` keyword retained at that boundary. Omission differs from an explicit `None`; unequal old and new arguments reject the write before mutation. The default recording path is `unspecified`, not a claim about the caller.

## Routing input and selective lookup

The ledger CLI returns the same compact references for `--read-intent` and `--read-state` without a pointer. They include `keywords`, `summary`, `ledger_revision` and `references` to details. The response model asks for one detail with a pointer such as `--read-state --pointer /constraints/0`. On a read, `--expected-input-event-id` checks whether the session recorded that input. It neither selects a historical state nor requires the latest input. Use `--expected-revision` for a decision that depends on a particular state, such as the position of a list item. The [revision check](#mutation-contract-and-recovery) permits intervening intake alone.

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

| Field | Which input it identifies |
| --- | --- |
| Top-level `input_event_id` | The latest input Core recorded as current in the session (`latest_input_event_id`). |
| `answered_input_event_id` | The input the model most recently named in an interpretation update, criterion ownership binding or work registration. The ID does not show that the model sent an answer. |
| `keywords_input_event_id` | The input named by the last update that supplied `routing_keywords`. An update that omits that field leaves this ID unchanged. |
| `value.input_event_id` with `--read-state --pointer /response_route` | The input named at registration. A later intake updates the top-level ID and leaves the registration target unchanged. |

`unnamed_input_event_ids` lists valid inputs in receipt order. Core finds the highest receipt sequence among inputs named by model records and returns only inputs received after that sequence. If no record names a received input, Core returns all valid receipts. For inputs X, Y, Z, W received in that order, naming Z leaves only W in the list. Naming X afterward still leaves only W, even though the model never named Y. The list cannot identify all unanswered requests.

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

An event accompanying raw input is `input-observed` and contains event_id equal to the observation's input_event_id plus input_digest. Readers also recognize the historical `user-input-observed` event without changing its original ID or contents. Core records an interpretation update in a separate `intent-updated` event even if the same call includes an input. The update can name an earlier input. API-written events include ledger_revision and unique mutation_id; older imported events without them remain readable. The event's `recording_path` names the invocation path, such as `hook` or `cli`, not the sender. When reading a historical event, the response model reads its top-level `source` as that path; `agent` means the path was unspecified. If both path fields disagree, it reports that conflict without attributing the event to a human. Criterion, decision and conduct-entry `source` fields retain their separate meanings. [Canonical intake provenance](#canonical-intake-provenance) describes the events that link Claude Code inputs to transcript rows.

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

The session and observation receipts identify the ledger by `ledger_root`, `platform` and `session_id`. Pass these values to the ledger CLI as `--root`, `--platform` and `--session-id`. Version 1 receipts also contain a portable `state_path`. Both versions use the same lookup. A session-start receipt can precede the first recorded input.

The session-start hook delivers the session metadata in its fixed form, which identifies the session and holds no input ID. The host repeats session start after resume, clear, compaction and fork, so one current copy stays in model input. The hook records the digest of that session metadata for the session in `session-checks.sqlite3` under the ledger root. While the recorded digest matches the current session metadata, the input hook records each input without repeating the session metadata. When the record holds another digest, the input hook delivers the current session metadata once and updates the record. Only the session-start hook creates this delivery record. When the session has no record, or the update fails, the input hook supplies the session metadata in its per-input form, described below, with that input.

```json
{
  "schema_version": "session-intent-session-receipt.v2",
  "ledger_root": "/absolute/ledger-root",
  "platform": "codex",
  "session_id": "abc"
}
```

When the input hook supplies metadata in JSON, it puts the receipt in `hookSpecificOutput.additionalContext` for `UserPromptSubmit`. The host event name alone identifies no sender. The hook runner handles [Claude Code's input ID line](#canonical-intake-provenance) separately. A log of hook output does not prove that the model received it. See the [Codex hooks reference](https://learn.chatgpt.com/docs/hooks#userpromptsubmit).

```json
{
  "schema_version": "session-intent-observation-receipt.v2",
  "intake_status": "observed",
  "ledger_root": "/absolute/ledger-root",
  "platform": "codex",
  "session_id": "abc",
  "input_event_id": "sha256:..."
}
```

Both forms of the session metadata carry `context_selection` when the session runs through the context gateway: the session-start hook adds it to the fixed form, and the input hook adds it to the per-input form it supplies when the session has no start record or the record update fails. The field holds `native_provider` (the gateway's provider name), `procedure` (the absolute path of the installed `_shared/context_lifecycle.md`) and `native_dir` (the host's configuration directory: the Claude Code directory the gateway records, or the Codex home). It is provider metadata: it grants no permission and does not show that a selection was applied.

The per-input receipt gives the input ID and session coordinates from the same observation. Neither receipt contains the input text or its interpretation. Empty or failed intake supplies no receipt.

For writes the response model uses `ledger_root`, `platform` and `session_id` from the session metadata and the [ID of the input it chose to answer](#routing-input-and-selective-lookup). It never substitutes a later ID for that decision. Codex mutation binds to the host's CODEX_THREAD_ID, then GHOST_ALICE_SESSION_ID when the host reports no session; a conflict fails before a write. Without either binding, the caller explicitly selects session-id. Hook intake uses payload then environment identity and degrades when both are absent.

Explicit historical read-only snapshots and the library's explicit-session record_turn remain available for adapters/offline inspection. The guard prevents accidental session mixing; it is not a sandbox against a process that can change its environment or write storage directly. The session metadata proves no semantic update. The response model reports a write failure instead of changing root, identity or permissions to bypass it.

## Mutation Contract and Recovery

Core Python APIs expose record_turn, bind_legacy_acceptance_criteria and record_response_route. Each validates canonical identity, opens or joins a transaction, checks the named input and writes state plus an audit event. Legacy ownership binding and [replacement of a response route](#apis-and-cli) require the ledger revision that the response model used for its decision. Core code rejects unsafe IDs.

The .sqlite-authority.json cutover marker is written before the first semantic commit. A lost database requires explicit restoration; corrupt/unsupported databases fail closed instead of reactivating stale JSON.

When a session has a recorded input, the caller of `record_turn` names the input it answers in `expected_input_event_id` using [the per-input receipt or a ledger reference](#session-metadata-from-the-hooks). Core checks that the session contains that input, even when the caller includes new input text with the update. Recording a new input alone needs no previous ID.

If the update or the subsequent work selection depends on stored state, the response model includes the revision it used in the update request as `expected_revision` or `--expected-revision`. If neither depends on stored state, independent additions for the same input can proceed without a revision. If Core rejects a stale revision, the model reads the relevant changes and reconsiders the affected decisions. Core accepts a revision from the last model record through the latest ledger revision, inclusive. With no model record the lower bound is zero.

After committing a `--delta-json` update that names an input, the CLI returns `answered_input_event_id` and `ledger_revision` alongside `ledger_root`, `platform` and `session_id`. The response model uses that pair for [route registration for this input](#apis-and-cli) without reading the ledger again for those values. With `--snapshot`, the CLI returns the snapshot of its own update with the same pair. A standalone `--snapshot` reads the current state. The Python `record_turn` API retains the portable path mapping for existing callers. Only an explicit `--export-to` operation writes a portable copy and returns its `dir`, `state` and `events` paths.

The model never guesses a revision. If the write reply is lost, the model checks whether Core recorded the intended change before deciding what to do next.

`storage_transaction(root)` yields an operation-local connection. Nested calls receive that connection; only its owner commits/rolls back. Savepoints prevent a caught nested error from committing half a mutation. SQLite uses WAL, foreign keys, FULL synchronization and a ten-second contention wait, which is not a task-duration limit. Independent roots use independent databases. Repeated unversioned identical deltas carry no exactly-once guarantee.

Migration validates and atomically imports normalized JSON state plus ordered events, reconciling a pending audit event once. It preserves source files and records hashes. Reimport returns existing database state; corrupt sources create no partial session. Whoever runs the migration (the human user, the response model or a script) quiesces source writers before migration and uses database writers afterward. Copying JSON over SQLite is not recovery.

`read_session_state(..., recover_audit=False)` and `--read-state` are read-only; they do not reconcile staged input with the transcript. Unimported JSON preserves missing metadata and pending markers instead of manufacturing intake proof. recover_audit=True explicitly imports/reconciles validated JSON. read_session_events returns the intent ledger events in stored order; list_session_states includes database and unimported JSON identities. consumer_snapshot resolves compatibility paths through the intent ledger API. Callers report API failures rather than returning a false successful empty snapshot.

Whoever runs the live backup (the human user, the response model or a script) uses SQLite backup or a quiescent consistent copy with journal state. Copying only a live main file may omit WAL commits. JSON exports are inspection artifacts, not transactional backups. Stored summaries do not prevent tampering by a process with write access.

## Core Response Projection

The response model submits the work it selected under task-router for the input it is answering. Use the session metadata's `ledger_root`, `platform` and `session_id`, the input ID, the selected units and owned criteria, and the applicable boundary reference. Submit the [follow-up assessment](#the-response-models-declared-remaining-work) in the same [registration](#apis-and-cli). Core checks these bindings and records the selection.

The route answers the input the response model names. Recording another input or an SDK-started turn alone leaves that binding intact. When the response model names a different input, the previous route cannot supply that input's selection or declaration. A missing projection does not block bootstrap or intake. Consumers read the ready projection for current selection and the origin ledger for the current acceptance criteria. Exports and registry entries cannot replace those records.

A registration establishes neither authority to act nor a judgment about the answer. The response model follows verification-before-completion to decide whether to record a review.

A direct answer or a confirmation question follows the common contract without ledger access or route registration by the response model. It requires no separate remaining work declaration. These restrictions do not prohibit repair of Core code records that the human user's instructions authorize on a normal route.

The work_units registry freezes contracts by `(work_unit_id, contract_revision)`. Revision is an integer from one through `2**53 - 1`, excluding booleans. Each unit declares kind execution/nonexecution, boolean selectable and exact owner platform/session. Stored acceptance criteria freeze ID, summary and source. Same-revision kind, owner or definition changes fail; a newer revision is required. When the human user's authorization changes, the response model writes the changed work unit's `selectable` flag in its next route candidate; the flag itself does not prove that authorization. Selection cannot revive an older revision.

Each owned acceptance criterion carries both work_unit_id and contract_revision; a partial/malformed pair rejects the delta. Ownerless rows cannot enter ready selection or inherit ownership from a matching local ID.

This example uses an empty list because the model determined that the repair requires no later action.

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
  }],
  "declared_remaining_work": {
    "schema_version": "declared-remaining-work.v1",
    "control": "active",
    "items": []
  }
}
```

The routing_surface requires response_mode (`normal`) and boundary_contract (`required | n/a`). The optional reason is a compressed nonempty summary of at most 500 characters. Unknown fields/schema/enums, malformed supplied values, duplicate references, inconsistent owners, selection of a unit or criterion with selectable false and unbound references raise RouteSchemaError with code route-schema. The optional reason does not relax the binding to the input the model named, boundary reference, owner, selectable flag or acceptance criterion and source validation.

Selection covers only this response and may be empty. Unselected execution units may remain without activating work. An invalid route does not exempt an actual completion or partial completion claim from proof.

When the response model registers a route, Core code requires at least one selectable criterion in the specified revision of each selected execution unit. The writer returns `ready`, the session and input IDs, the `boundary_ref`, the event's `registration_sequence` and the resulting `ledger_revision`. Storage version 2 links the event to the submitted work-unit revisions and ordered selections in `route_units` and `route_criteria`. The reader resolves each selected criterion's summary and source through its frozen definition. The public criterion carries both its local `id` and the matching `criterion_id`.

For the current input, Core evaluates every selected execution unit and every selected criterion in one database snapshot. When the reply contains a report block, Stop distinguishes a stale registration for this input from a missing registration. A stale registration cannot support a completion claim.

When a caller reads the stored route, Core code checks the stored fields and references. Malformed records return `route-schema`. For a valid record Core returns the stored selection with `current_input_event_id`, the input ID it checked against the registration. Stop checks the input the model named and never substitutes a newer receipt. Core marks the route `stale` if that ID differs from the registered ID, a selected criterion disappeared or its summary, source or eligibility changed, or a selected execution unit no longer has any selectable criterion in its recorded revision. Reading leaves the original registration intact.

Core code writes `response-route.v2` and reads stored v1 routes at the existing route boundaries. It reads legacy `admitted` as `selectable`, `continuation_feedback` as `declared_remaining_work`, `continuation-feedback.v1` as `declared-remaining-work.v1`, `required_unprocessed` as `items` and `human-stop` as `model-reported-human-stop`. Equal aliases describe one value; conflicting aliases fail the route schema check. For a criterion with both selection keys, both values must be equal booleans. A missing key or an invalid single legacy key keeps the existing source default and sticky-true behavior. Core code authenticates the original stored route or completion candidate before comparing the supported old and new field representations; reading does not rewrite historical records or their digests. A real input, owner, revision or criterion change still prevents reuse of the earlier response review.

### The response model's declared remaining work

For each registration, the response model supplies `declared_remaining_work` for the named input and selection. Each submission replaces the whole list. The model assesses whether the instructions and selected criteria require authorized work in a later host invocation. Uncertainty about whether the current task will succeed does not by itself make that decision uncertain.

- List all known follow-up actions, even when other actions depend on a pending result. Mark a missing prerequisite for a required action with `prerequisite: missing`.
- Supply an empty `items` list when no later action is needed. This makes no claim about completion.
- Only when no follow-up is established and a specific missing result determines whether any is needed, supply `{"decision":"undecided"}` as the entire field. Core records the selection without a declaration, replacing any earlier declaration for the current selection.

The following declaration names one required action whose prerequisite is available.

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

The model selects `active` or `model-reported-human-stop` for `control` and `ready` or `missing` for each `prerequisite`. Each row has nonempty model-supplied `reason` and `next_information`, and nonempty references to selected owned criteria with selectable true. Core code's Stop notice shows each row's `reason` and `next_information` to the human user, so the response model writes them in the human user's language. `model-reported-human-stop` records the response model's report of a human stop instruction; Core code does not authenticate that instruction. Rows cannot overlap. `source_refs` is an explicit list and may be empty when current information needs no original lookup.

The canonical route writer authenticates each `(candidate_reference, source_id)` selector against an existing immutable candidate in the exact owning root and platform/session, verifies its original, and stores only authenticated source-reference metadata. A source ID is local to its candidate. Inline originals remain in their existing Core code record; the declaration copies neither text nor bytes. A fabricated, changed or unavailable original rejects the declaration and rolls back the route transaction. The input the model named and the declared boundary continue to bind the normal route.

Stop and `read_response_route` report the declaration as recorded without opening cited files. The native registration digest covers the original route metadata, declaration and ordered choices. A legacy event hashes the original stored projection, including its registration-time `ready` status. The reader uses the recorded digest to check the corresponding representation. The returned sequence, current input ID and eligibility changes describe the lookup.

Core rejects omission of the field on submission. A stored selection without a declaration remains readable. A reviewer can judge a delivered reply under its verified selection without changing what the response model declared. To cite a source again, submit only `candidate_reference` and `source_id`. Core authenticates the original again.

### APIs and CLI

```python
record_response_route(root, platform, session_id, expected_input_event_id,
                      candidate, boundary_ref, *, expected_revision=None, transaction=None)
read_response_route(root, platform, session_id, *,
                    expected_input_event_id=None, transaction=None)
check_remaining_work_item(root, platform, session_id, *, expected_input_event_id,
                          registration_sequence, item_index, transaction=None)
read_response_route_at(root, platform, session_id, registration_sequence, *, transaction=None)
bind_legacy_acceptance_criteria(*, root, platform, session_id, work_unit_id,
                                contract_revision, expected_input_event_id,
                                expected_revision, expected_criteria,
                                transaction=None)
```

The route writer verifies that Core code recorded the named input in this session. It atomically writes the answered input ID, registry, selection, any declaration, latest registration reference, revision and `response-route-recorded` event. An unrecorded input raises `route-binding`. The public event reader returns the digest and selected identities.

The response model passes the `ledger_revision` it used to decide the selection and remaining work as `expected_revision` in Python or `--expected-revision` on the CLI. For an update based on its last registration, the model takes `ledger_revision` from the write receipt without a lookup. The receipt is not a route candidate. For a decision after a semantic update, it follows [the write procedure](#mutation-contract-and-recovery). To read the stored route and the current `ledger_revision` together, the model uses `session_intent_ledger.py --read-state --pointer /response_route` with the session metadata. The lookup's top-level `input_event_id` identifies the latest intake. The model keeps the ID of the input it is answering even when a later input arrives. When answering a new input under an unchanged interpretation, the model uses the new input's ID for any required registration. The event's `registration_sequence` identifies a historical registration and cannot substitute for `ledger_revision`.

Core code checks the revision inside the write transaction. Only a session without a stored route permits registration without a revision. Replacing any route, including a stale route or one for a different input, requires a revision. An intervening interpretation, ownership binding or route registration invalidates the earlier revision. Hook intake alone leaves it valid. When binding and registration share a transaction, Core code checks the supplied revision before binding and uses the resulting revision for registration.

On a missing or stale revision, Core code returns `route-binding` and commits no part of the request. The response model reads the changed interpretation or route and its revision, reassesses the selection and remaining work, and registers a new decision only if needed. It never attaches a newer revision to a delayed request. If the original reply was lost, the model first checks whether Core code already recorded the intended decision.

Use `--read` to read the latest selection and its current eligibility. The result's `registration_sequence` is null when the event for a legacy route cannot be identified uniquely. Use `--read --registration-sequence N` with the original root, platform and session to read the input, work units and criteria selected at positive event sequence N. This read checks the stored digest for native registrations and returns the recorded selection even after another registration, a new input or a withdrawal. It makes no current eligibility judgment. For an explicitly requested sequence, a missing event returns `registration-not-found` and a different kind of event returns `not-registration`. When the session’s stored latest reference points to a missing event or to another event kind, `--read` returns `route-schema`. A damaged native registration also returns `route-schema`. A legacy event can supply only part of the original registration. The reader marks unavailable fields and reports whether it could verify the digest.

When the response model needs a cited original to resume one item, it calls `response_route.py --check-remaining-item INDEX --expected-input-event-id ID --registration-sequence N` with the same root, platform and session. It takes ID and N from the route it read and counts items from zero. Core checks that the route still answers ID, is ready, has sequence N and contains INDEX before checking only that item's references. If the selection has changed or N is unknown, the model cannot use that index. It reads the current selection again if needed.

The result identifies the input, registration and item. Its `source_issue` is null if no reference failed, including when the item has no references. Otherwise it reports the first issue (`source-unverified`, `source-owner-unbound`, `source-changed` or `source-unavailable`). The model holds only work that depends on the affected source and continues independent authorized work. This observation does not change the declaration or any recorded judgment.

The reader uses only the canonical SQLite row and returns None without creating storage when none exists. It does not read compatibility JSON for routes. Consumers pass one storage_transaction connection to route and origin-state reads for an atomic snapshot. Nested writes retain savepoint/outer rollback behavior.

`ledger-root-unavailable` means the caller supplied no exact absolute ledger root; it does not report a judgment about the human user's authorization. In an older failure report, `authority-unavailable` names this same missing-root condition. Reading that report does not require a new parser or rewriting the historical error.

The CLI is `_shared/response_route.py --root <ledger_root> --platform <platform> --session-id <session_id> --expected-input-event-id <input_event_id> --expected-revision <ledger_revision> --boundary-ref <boundary-id> --candidate-json <candidate-json>`, where `<input_event_id>` identifies the input the model is answering. Use `--read` without mutation arguments for inspection. Writes require the explicit session identity to match the session that the host reports. Reads may target explicit history. Success returns JSON. A typed error returns {error, message} on stderr with nonzero exit.

### Canonical intake provenance

`canonical_intakes` links a platform and session to the current input's ID, digest, character count and event sequence. A foreign key points to the intake event. On both Codex and Claude Code the input hook records a nonempty prompt on receipt. Core stores the text in `core_input_texts` under the platform, session and input ID, linked to that event's sequence. Neither receipt nor a host role proves who sent the input.

On Claude Code, `stage_native_input` records the input and queues a transcript lookup in one transaction. The queue entry and `native-input-staged` event refer to the existing input ID. The hook runner can include that ID in a `UserPromptSubmit` system message so the adapter can find the corresponding transcript row.

Before a bound Claude Code `PreToolUse` or `Stop` hook runs, `reconcile_native_inputs` asks the adapter to locate each queued input. The adapter follows the ID line's parent rows to a matching prompt in that session. Equal text alone cannot identify the row. A legacy entry without an input ID uses the host prompt ID and excludes rows an ID line could identify. Core can record that legacy input at reconciliation even when no matching text is available to store.

Core records `native-input-resolved` with the location and link key of a matching row. For an SDK input Core also records the context source in `core_context_intakes`. If a row is missing, ambiguous or unavailable, Core records `native-input-unlocated` only when it locates a later queued input. Otherwise the queue waits. A read error also leaves the lookup pending. These row lookups do not record an already received input again. If reconciliation raises an exception, the runner reports the failure and continues the hook. Core records the first failure and changes of error type as events and keeps the count and timestamps in session state when writable.

Session metadata without canonical provenance can register without another observation only when its event, digest, count and owner match canonical audit evidence. Intake from the host supplies an authoritative sequence boundary. Without one, import sources must match SQLite legacy_migrations hashes; Core Python code reconstructs and compares the exact imported audit prefix, including a pending event, and requires the current observation after that prefix. Those hashes attest import provenance, not current authority for a route or an acceptance criterion.

Registration persists the canonical record atomically. Missing/changed sources without that trusted sequence boundary remain unresolved and cause binding error. Whoever runs the provenance restore (the human user, the response model or a script) restores the required provenance evidence and must not fabricate input. Import clears copied projection stamps and stales routes.

### Guarded legacy ownership

For selectable ownerless criteria matching an existing current owner's latest frozen execution contract, the response model following the selected procedure reads complete criterion rows and ledger revision. It passes --bind-legacy-criteria-json containing only work_unit_id, contract_revision and exact expected_criteria snapshots, plus --expected-revision and the current route candidate and session metadata.

Core Python code requires canonical intake, a valid ledger revision, the selectable same-session execution unit at its latest revision and exact frozen definitions. It compares full row snapshots with type-sensitive values and rejects ambiguous rows, partial ownership or collisions. It adds only the owner pair, preserving order, definition and the selectable flag, and writes the ownership audit event.

The CLI binds rows and registers the route in one transaction; either failure rolls back both. Library callers pass the same storage_transaction connection to obtain that boundary. The response model must not resubmit rows through the semantic writer, which creates distinct owned entries. Binding creates no acceptance criteria and does not change whether they can be selected and does not mark completion.

## Forbidden persistence

For intake events and intent-state fields, callers store only compressed semantic summaries and defined audit metadata. They must not copy raw user prompts, system/developer instructions, tool output, credentials/tokens/API keys/private keys or external fetch bodies into those records.

The ledger stores original inputs in `core_input_texts` and each final text supplied at Stop in `core_reply_texts`. The writer adds a `core_reply_links` row only for an identified input. When Core establishes the work selection, the link retains its registration sequence and the model's interpretation at delivery (`current_goal`, `constraints`, `non_goals` and `latest_scope` when recorded). A later change to current state cannot rewrite this interpretation.

### Reply traces

Use the exact ledger root, platform and receiving session from the receipt in `GHOST_ALICE_SESSION_INTENT_ROOT`, `GHOST_ALICE_PLATFORM` and `GHOST_ALICE_SESSION_ID`. From the skills root, run the first command for one reply or the second for a JSON Lines export. Both return original text. Only `--include-parent` reads inputs from the reported sending session, which can expose other dialogue. The regular state export retains its previous scope.

~~~sh
python -B _shared/completion_assessment.py trace-replies --reply-key KEY
python -B _shared/completion_assessment.py trace-replies --include-parent --jsonl
~~~

The Codex adapter requires an owning session header, a host turn triggered by thread creation or message delivery and a matching named tool result. It excludes inherited forks. The request retains the reported source session, host parent turn, receiver turn, trigger and stable event ID. A missing closing delimiter or host truncation flag marks a fragment as `truncated`. The final message must have a matching host turn, phase, stable ID and exact Stop text. Conflicting observations stay separate from the reply target. Core appends these facts to `core_delegations` and `core_reply_origins`. Existing keys and explicit links stay unchanged.

`kind` distinguishes `direct`, `delegation`, `resume` and `unknown`. Only `input_event_id` names the model's confirmed target. The `host-turn` status identifies an observed pair from Claude, Antigravity or Aside. `observed_input_id` ties the native response to a unique input with the same link key and prompt digest. Matching an existing declared target retains `explicit` and its current registration sequence. Repeating the text in a new turn preserves both pairs. Neither a user role nor a delegation authenticates a human author. Unbound observations appear in `observed_requests`. The parent lists available inputs for the sending turn and marks multiple matches as ambiguous. A single turn match does not establish authorship or approval.

If Stop never arrived, run `python -B _shared/completion_assessment.py capture-delegation --turn-id TURN` on an initialized Codex ledger. It reads only the selected turn's delegation into the archive and never supplies an answer from history. The trace shows `no-reply` until a reply is recorded. If the final host row appeared after a `final-pending` Stop, add `--reply-key KEY` to confirm that specific observation. Core appends a confirmation only for matching original evidence and exact delivered text. No other unlinked answer changes.

The reviewer follows the installed verification-before-completion skill's `references/response-review.md` procedure. The review API stores the target, claim positions and source references in `core_completion_candidates` and the judgments in `core_completion_responses`. Both point to the original reply. Reading historical drafts or proof assessments cannot attach their verdicts to a delivered answer.

Current `conduct_feedback` contains open corrections only. Setting a correction to `encoded` removes its prose from current state and records its ID in `retired_feedback_ids`. Semantic-change audit entries retain field names and before/after digests, not additional copies of current or prior values. Authority-bearing constraints, owned acceptance criteria and correction links retain their separate contracts.

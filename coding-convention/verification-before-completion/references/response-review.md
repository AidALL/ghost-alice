# Response Review

## Before delivery

When [What to record](../SKILL.md#what-to-record) requires a review of the upcoming answer, the response model identifies the authorized reviewer and how that reviewer can obtain the delivered reply. It gives the reviewer the relevant input references, the evidence locations and the original verification times through a permitted channel. The reviewer can act in an authorized review session or a later invocation. A requirement for independent review rules out self-approval.

The response model selects the review criterion and declares the later action under session-intent-analyzer's `references/ledger-schema.md`, section Core Response Projection. It tells the user who will review the reply. If the reviewer or access is missing, it explains the gap and marks the prerequisite missing. The criterion remains unresolved until the required review is recorded. A required block that covers this criterion uses the [partial format](#partial-result).

In this example the user requires an independent review of the repair report in chat. The model selected criterion `AC1` for that review. The reviewer has access to the original test results. The model supplies this value for `declared_remaining_work` because the reviewer still needs the reply.

```json
{
  "schema_version": "declared-remaining-work.v1",
  "control": "active",
  "items": [{
    "criterion_refs": [{"work_unit_id": "repair", "contract_revision": 1, "criterion_id": "AC1"}],
    "reason": "The independent reviewer needs the delivered repair report.",
    "next_information": "Compare that reply with the original test results and record the review.",
    "prerequisite": "missing",
    "source_refs": []
  }]
}
```

## Select original sources

For a recorded response review, the response model selects the originals that support its claims. It cites a qualifying original directly, even when a separate report summarizes it. Within the granted permissions it keeps each source readable and unchanged at its original path through recording. If authorized work changes the source, the reviewer checks which claims still have original evidence.

- For a claim about a file's current contents, the response model cites the file itself. A snapshot cannot show whether that file changed later.
- For a one-time result, the response model uses an original record that meets these conditions and contains only that output. The model never uses a host transcript or shared log as the record or copy source for a one-time result. If no qualifying record exists and the human user's instructions, project instructions and host permissions allow storage, the model chooses a location before execution and captures the first output there.

If the model already observed a one-time result without a qualifying record, it may save the result once under the same permissions. A tool must copy the complete original bytes directly from the retained tool result object or from a file containing only that output. The model preserves the original locator and observation time. It never reconstructs evidence from displayed text, conversation context, a summary or a later run.

Keep evidence separate from temporary judgment files. A review grants no permission to delete or indefinitely retain an original. Reading a historical review does not verify current conditions. For a current claim the response model applies [Verify or reuse](verify-or-reuse.md#decision-rules) to the cited originals.

If no permitted source qualifies, the response model leaves only the dependent part of the review unresolved and continues independent authorized work.

## Deliver

The host displays the answer and ends the turn. The response model cannot call tools after final output in that turn. A declaration does not start a reviewer or authorize another session.

Stop checks the applicable route and the format of any report block in the supplied text. It reports problems, unresolved criteria in a partial block and declared work. Native Stop events lack a stable message ID. With an available ledger, Core records each supplied answer as a separate observation. Stop never transfers an earlier judgment by matching the turn or text. A quiet Stop supplies no evidence of success. A recording-only error does not call for resubmission. Do not invoke Stop to obtain a status or to start a review.

## Prepare and record the response review

After delivery the authorized reviewer identifies the requested reply and uses the following commands through the host's shell tool. The original ledger must be accessible under the reviewer's authorized session identity. A reviewer in another session cannot assume the original session's identity. If the reviewer can inspect the reply but cannot record its findings there, it returns the findings and identifies the missing record.

The reviewer resolves `CORE_API` to `../../_shared/completion_assessment.py` from the directory containing this installed reference. For explicitly authorized source-tree execution it uses `_shared/completion_assessment.py` in the named checkout. It keeps the runtime location separate from the ledger root. For these commands only, it sets `GHOST_ALICE_SESSION_INTENT_ROOT`, `GHOST_ALICE_PLATFORM` and `GHOST_ALICE_SESSION_ID` from the session metadata's `ledger_root`, `platform` and `session_id`.

### Identify the reply

If the reviewer lacks the reply key, it sets `INPUT` to the input event ID of the request that the answer addressed and lists the linked keys. It uses the requested reply's `reply_key` as `KEY`. If it already holds that exact reply in full, it adds `--without-text` to `read-reply` to get the original selection and existing reviews without another copy of the text.

```bash
python3 "$CORE_API" list-replies --input-event-id "$INPUT"
python3 "$CORE_API" read-reply --reply-key "$KEY"
```

The reviewer checks the complete text and the original `input_event_id`, selected work and contract revision in `route`. Equal texts can have different keys. If the target or its selection is ambiguous or missing, the reviewer leaves the review unresolved. It never substitutes a draft, another reply or a later selection. The reviewer can review an identified reply under its verified selection even if the original registration had no follow-up declaration.

The reviewer judges the whole reply against the selected criteria and the model's interpretation at delivery. When Stop confirms the selection, `read-reply` returns the available fields in `intent_at_delivery` (`current_goal`, `constraints`, `non_goals` and `latest_scope`). To check that interpretation when necessary, the reviewer retrieves the original input with `--read-input` and the linked `input_event_id` or earlier instructions with `--read-input-range` under session-intent-analyzer's `references/ledger-schema.md`, section Routing input and selective lookup. The user's instructions take precedence. A missing instruction that could change the verdict leaves that judgment unresolved.

`read-reply` returns the recorded `reviews` for that key and their combined `review_status`. An empty list means `unreviewed`. For `conflict` the reviewer reports the opposing judgments and leaves the disagreement unresolved. If Core cannot authenticate a record, the reviewer reports the lookup failure. It never selects a verdict by recency or by the survival of an evidence file. For a request to retrieve an existing review, it reports the recorded findings and stops here.

### Prepare the claim bindings

The reviewer locates the [original sources](#select-original-sources) in the reply's citations or the authorized handoff. It verifies that each source still represents the original observation. Core first measures its length and digest at preparation and checks them again for a new supported judgment. That comparison cannot detect an earlier replacement.

The reviewer supplies a separate `--source` with each distinct absolute path. For an explanation it supplies one `--claim-span START:END` per assertion that needs evidence. It counts Python string characters in the complete original text from zero and excludes the end position. It uses `0:LEN` with the actual character count only if the entire answer is one claim.

```bash
python3 "$CORE_API" prepare-response --reply-key "$KEY" --source "$ORIGINAL_SOURCE" --claim-span "$START:$END"
```

For a [completion or partial completion block](#completion-blocks), Core derives the claims from the block. The reviewer supplies the original ISO 8601 verification timestamp with its time zone as `ORIGINAL_TIME`. If the selection contains more than one work unit, the reviewer identifies the one that the block covers with `--work-unit-id`. A later clock reading cannot supply a missing original time.

```bash
python3 "$CORE_API" prepare-response --reply-key "$KEY" --source "$ORIGINAL_SOURCE" --verified-at "$ORIGINAL_TIME" --work-unit-id "$UNIT"
```

Core returns `candidate_reference`, the claim and response bindings and the source IDs, locators and digests. Preparation supplies no verdict. The reviewer keeps judgments about context used on a later input separate from the review of this reply.

### Judge the claims and the whole reply

1. The reviewer checks each returned source locator against the cited original. It maps each `bindings[].claim_index` to the original claim and compares it with the cited sources and applicable criterion. It reuses an original passage only under [Verify or reuse](verify-or-reuse.md#decision-rules). Otherwise it reads the needed passage at the original locator. A summary or another model's verdict cannot replace it.
2. After those comparisons, the reviewer judges the complete reply, including any prose outside the block, against the objective and constraints in force at delivery. It checks whether the reply covers the requested result, discloses unresolved criteria and stays within the evidence. A supported claim about a failed test can accurately report a failure.

The reviewer writes exactly `claims` and `response` to a permitted UTF-8 JSON file `REVIEW`. It supplies one judgment per claim binding and one for `response_binding.binding_id`. Each judgment gives a verdict (`supported | unsupported | unavailable`), the `sources[].source_id` values actually inspected and a reason. A supported factual claim needs inspected evidence. For an unsupported claim the reviewer identifies the conflict. For an unavailable observation it names the gap.

This example covers one claim. The reviewer uses the actual IDs from preparation.

```json
{
  "claims": [{
    "binding_id": "<bindings[0].binding_id>",
    "verdict": "supported",
    "source_ids": ["<sources[0].source_id>"],
    "rationale": "The original run reports one failure in the named regression."
  }],
  "response": {
    "binding_id": "<response_binding.binding_id>",
    "verdict": "supported",
    "source_ids": ["<sources[0].source_id>"],
    "rationale": "The reply identifies the failed check the user asked about and leaves the fix unverified."
  }
}
```

The reviewer sets `REFERENCE` to the returned `candidate_reference` and submits both judgments.

```bash
python3 "$CORE_API" record-response --candidate "$REFERENCE" --judgment-file "$REVIEW"
```

Core checks the bindings and records the review against the identified reply. It does not compare meaning or decide truth. The reviewer checks the exit status and JSON receipt. On success, `response_reference` identifies this review. Its `status` distinguishes support for all claims and the reply (`reviewed`), a rejection (`unsupported`) and an unresolved judgment (`unavailable`). A failed command with `status: unavailable` supplies no review receipt. The reviewer reports the finding to the requester without repeating the reply.

## Completion blocks

The response model uses the same format on every host. It includes exactly one nonempty top-level `- evidence:` section. It gives each independently judged claim its own entry with `claim`, `criterion`, `evidence` and `verdict` on separate lines. A bare `pass` or `fail` reports whether the result met the criterion.

In a partial block, `scope: partial` describes coverage. List each unresolved criterion as `criterion-id: reason`. The answer's `[focus: …]` line separately names the judgment target (`micro`, `meso`, `macro` or `meta`). A macro judgment can have partial coverage.

Replace the sample claims and locators below with actual results. The examples show the format only. The model uses `[source: user-said]` to attribute a criterion to the human user. The tag cannot prove who supplied it.

### Full result

```text
[completion-check]
- acceptance-criteria:
  - target: The requested behavior passes its regression [source: user-said]
- claim-evidence-map:
  - claim: The requested behavior passed its regression
    criterion: target
    evidence: Original regression output with source locator
    verdict: pass
- unverified:
  - none
- evidence: Original regression output with source locator
```

### Partial result

```text
[partial-check]
- scope: partial
- acceptance-criteria:
  - target: The requested behavior passes its regression [source: user-said]
  - installed: The installed behavior is verified [source: user-said]
- claim-evidence-map:
  - claim: The requested behavior passed its regression
    criterion: target
    evidence: Original regression output with source locator
    verdict: pass
- unverified:
  - installed: Installed observation is unavailable
- evidence: Original regression output with source locator
```

## Recording-only failures

On failure the reviewer retains the original result and the reported reason. Preserve immutable judgments, supported original proof and original observation times. A missing record leaves the required review unresolved. The reviewer corrects only a dependency of authorized work when new information changes the next action. If the outcome of recording is unknown, it first checks the existing reviews for that reply. A recording failure alone gives no reason to repeat the work or the answer.

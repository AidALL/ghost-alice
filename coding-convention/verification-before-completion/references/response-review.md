# Response Review

The response model selects the work and applicable criteria for the input it is answering. Core checks the owner, work unit, contract revision and eligibility of the selected criteria. The ledger's `selectable` flag indicates eligibility only. Core records the model's judgments about the draft and its claims. At Stop, Core compares the final text the host supplies with the recorded review when it can identify the input and selection.

## Authority and response route prerequisites

The response model [registers the selected work and its follow-up decision](../../../task-router/SKILL.md#select-the-next-action) for the input it is answering. Before a new review, it checks the relevant results it can obtain now. A required check in a later call is itself a follow-up action. If no action is known and the decision depends on a result the model cannot obtain now, it tells the user which result is missing and defers review and delivery of this draft. Preparation and first recording require a current selection and a declaration listing the actions or explicitly listing none. The model updates only a missing or outdated registration.

Keep Core code APIs, runtime modules, intent ledger, project checkout and installed skills as separate exact locations. A transported path or available protocol does not establish admission, origin or approval.

## Select original sources

For a recorded response review, the response model selects the originals that support its claims. It cites a qualifying original directly, even when a separate report summarizes it. It keeps the cited files readable at the same paths through recording. For a new supported judgment, Core checks the cited files against the lengths and digests recorded during preparation.

- For a claim about a file's current contents, the response model cites the file itself. A snapshot cannot show whether that file changed later.
- For a one-time result, the response model uses an original record that meets these conditions and contains only that output. The model never uses a host transcript or shared log as the record or copy source for a one-time result. If no qualifying record exists and the human user's instructions, project instructions and host permissions allow storage, the model chooses a location before execution and captures the first output there.

If the model already observed a one-time result without a qualifying record, it may save the result once under the same permissions. A tool must copy the complete original bytes directly from the retained tool result object or from a file containing only that output. The model preserves the original locator and observation time. It never reconstructs evidence from displayed text, conversation context, a summary or a later run.

Keep evidence separate from temporary drafts and judgment files. A review grants no permission to delete or indefinitely retain an original. When a caller asks to reuse the review for current work, Core checks the cited originals again.

If no permitted source qualifies, the response model leaves only the dependent part of the review unresolved and continues independent authorized work.

## Prepare and record the response review

Use this procedure only for the outgoing answer selected by the [finalization sequence](../SKILL.md#finalization-sequence). The response model submits both judgments. Core records the original locations, byte ranges and digests. A changed or missing original cannot support a new judgment. Retrying an identical recorded judgment returns its original receipt.

The response model chooses one interface per step. It uses the CLI for existing UTF-8 files. For a new draft, it can use an authorized Python tool that passes text unchanged without exposing private content in command arguments or logs. Otherwise it uses permitted files and the CLI. The CLI returns UTF-8 JSON.

Establish the following values before constructing the call. Use the current trusted runtime binding and the same session metadata used for response route registration.

| Value | Authoritative origin and meaning |
| --- | --- |
| `CORE_API` | For a tool call by the response model, resolve `../../_shared/completion_assessment.py` from the directory containing this installed reference. The skill catalog supplies that absolute reference path. For explicit source-tree execution, use `_shared/completion_assessment.py` under the root of the checkout that the task names. Hooks use their registered runtime API. Each API loads its own deployment’s ledger and helpers; the calling shell needs no `GHOST_ALICE_CORE_ROOT`, `GHOST_ALICE_SKILLS_DIR` or `GHOST_ALICE_RUNTIME_SHARED_DIR`. A missing selected API is an installation error. |
| `LEDGER_ROOT`, `PLATFORM`, `SESSION_ID` | The `ledger_root`, `platform` and `session_id` fields of the current session metadata. The [input references](../../../session-intent-analyzer/references/ledger-schema.md#routing-input-and-selective-lookup) distinguish the latest receipt from the input the model selected for review. |
| Current response route | The ready route that the response model registered through task-router for this session and the input it is answering. A later intake alone does not change that selection. A completion review selects exactly one owned work unit. When the route selects several, pass its exact `--work-unit-id`. An explanation review binds an answer that carries no completion or partial completion block. |
| `ANSWER` | For the CLI, an authorized absolute path to the complete draft in Markdown. Use an existing exact draft directly or write the draft once with the host's file tool. For required blocks, follow [Completion blocks](#completion-blocks). |
| `ORIGINAL_SOURCE` | Absolute path to a file the response model selects under [Select original sources](#select-original-sources) to support the draft. The model repeats `--source` for each distinct file without duplicating a qualifying source. |
| `ORIGINAL_TIME` | The original timezone-bearing verification timestamp for a completion or partial completion block. Omit it for an explanation prepared from new source paths. Retained completion proof keeps its original time. A later clock reading cannot supply a missing original time. |
| `CLAIMS` | For a CLI explanation with new sources, an authorized absolute path to a JSON string array of exact statements from the draft. The model selects every source-backed assertion that needs verification. Core retains the original wording, accepts line-ending differences only for a single original wording, and rejects duplicate claims even across LF and CRLF. |

If a required binding or original observation is unavailable, report that recording dependency as unresolved; do not infer a module root from the ledger directory. An authenticated explanation review that the human user explicitly requested needs the current response route but not an acceptance criterion of execution work or a previous completion record.

For an explanation with new sources, the model selects every claim that needs verification. In Python, it writes each claim once, then joins the same strings with the surrounding text and separators to preserve the requested wording and layout.

In Python, import `completion_assessment` from the directory containing the selected `CORE_API`. Use the current host environment for `source` with the three session values shown in the CLI example. Use the absolute original paths for `paths`. For example, when the answer consists of two claims on separate lines, the model supplies `first` and `second` once:

```python
claims = [first, second]
draft = "\n".join(claims)
prepared = completion_assessment.prepare_response_review(
    source, response_text=draft, source_paths=paths, claim_statements=claims)
```

For completion or partial completion, omit `claim_statements` and supply `verified_at`. For retained proof, pass `source_paths=[]` and `reuse_candidate` without `claim_statements`. Supply `work_unit_id` when the route requires it. Return the preparation receipt to the model before it judges the draft.

For the CLI, set these environment values for this process only. This example prepares a new completion block.

```bash
GHOST_ALICE_SESSION_INTENT_ROOT="$LEDGER_ROOT" \
GHOST_ALICE_PLATFORM="$PLATFORM" \
GHOST_ALICE_SESSION_ID="$SESSION_ID" \
python3 "$CORE_API" prepare-response \
  --response-file "$ANSWER" --source "$ORIGINAL_SOURCE" --verified-at "$ORIGINAL_TIME"
```

For an explanation with new sources, replace `--verified-at "$ORIGINAL_TIME"` with `--claims-file "$CLAIMS"`. For retained proof, replace all new `--source` arguments with `--reuse-candidate` and the original candidate reference. Omit the claims file and verification time. Core retains the original claim bindings and verification time.

Core code saves an immutable candidate in the ledger that the session metadata names. The receipt supplies `candidate_reference`, source IDs with their locators and digests, and `response_binding.binding_id`. It does not return source bodies or another copy of the answer. The caller retains the draft it submitted. Each `bindings[]` entry supplies a derived `binding_id` and `claim_index`; completion entries also identify the acceptance criterion by `id`, `work_unit_id` and `contract_revision`. For retained proof whose original claim wording is needed, use the same validated source/session environment to invoke `python3 "$CORE_API" read-claims --candidate "$ORIGINAL_CANDIDATE" --index 0`, replacing the candidate and zero-based index with the selected original coordinates. This explicit lookup authenticates the original owner and returns only selected original bindings. The model uses the returned IDs. Preparation alone supplies no verdict.

The response model then performs two distinct judgments in order:

1. Map each returned `bindings[].claim_index` to its authored or explicitly retrieved original claim, then compare it with the original sources and, for completion, its identified acceptance criterion. Reuse a passage only if the model still has the original content from the cited source in context and [verify-or-reuse](verify-or-reuse.md#decision-rules) permits it. A summary or a delegate’s verdict cannot replace the passage. For missing content, a conflicting source reference or a required recheck, use the locator to read only the affected portion. For literal text, lines or a JSON pointer, use `_shared/source_lookup.py` as described in task-router's `references/context-selection.md`. Use original bytes when decoding is insufficient. Produce a separate judgment per binding with the inspected `source_ids`, supporting/contradicting/unavailable evidence and its implication. Finish this claim comparison before reviewing the answer as a whole; authenticated explanations that the human user explicitly requested require these recorded per-claim judgments too.
2. Use those completed comparisons, the complete submitted draft, and the human user's current objective and constraints to judge the whole answer. Determine whether it supplies the requested result, respects scope, preserves unresolved acceptance criteria and avoids broader unsupported conclusions. Retain this separate judgment; agreement with individual sources alone does not establish whole-response adequacy.

The model supplies exactly `claims` and `response` in `review`. It uses the IDs from the preparation receipt and writes the rationale for each judgment. The following example shows the shape.

```json
{
  "claims": [{
    "binding_id": "<one bindings[].binding_id from prepare>",
    "verdict": "supported",
    "source_ids": ["<inspected sources[].source_id>"],
    "rationale": "The identified original observation supports this exact claim and acceptance criterion because ..."
  }],
  "response": {
    "binding_id": "<response_binding.binding_id from prepare>",
    "verdict": "supported",
    "source_ids": ["<inspected sources[].source_id>"],
    "rationale": "Using the completed claim comparisons, the complete answer satisfies the stated objective and constraints because ..."
  }
}
```

Supply one per-claim judgment for each returned binding, with no missing or duplicate bindings. Each judgment uses `supported | unsupported | unavailable`, a substantive rationale and the IDs of sources actually inspected; a supported factual claim requires inspected sources. For unsupported, identify the conflicting original or the answer passages that cannot both hold under the same subject, time, conditions and scope. An internal contradiction needs no invented external source ID. Use unavailable when the necessary evidence cannot be established. An authenticated explanation that the human user explicitly requested cannot use `claims: []` or place its per-claim judgments only inside `response.rationale`. The `response` object records the separately reached whole-response judgment. An explanation based on retained proof uses the original claim bindings and evidence. Core keeps the original claim rationales for a matching assessment.

After both judgments, call `completion_assessment.record_response_review(source, prepared["candidate_reference"], review)` in Python. If the tool starts a new process, use the candidate reference from the preparation receipt and the same session values. For the CLI, set `REFERENCE` to the same candidate reference and use the host's file tool to write the JSON object to an authorized absolute scratch path `REVIEW`. Run the following command.

```bash
GHOST_ALICE_SESSION_INTENT_ROOT="$LEDGER_ROOT" \
GHOST_ALICE_PLATFORM="$PLATFORM" \
GHOST_ALICE_SESSION_ID="$SESSION_ID" \
python3 "$CORE_API" record-response \
  --candidate "$REFERENCE" --judgment-file "$REVIEW"
```

Core code validates schema, source integrity, owner/input/contract bindings and the submitted judgments, then atomically stores the per-claim judgments and the whole-response judgment in the ledger. It does not compare meaning or decide truth. Successful recording returns `status: reviewed` and assessment/response references without the answer body. The response model follows [Deliver](#deliver) to submit the unchanged reviewed draft through host output. An internal recording operation does not itself require a new status answer. Atomic storage does not combine the two judgments, and matching bytes do not prove semantic support.

Check the Python result or exception, or both CLI exit status and returned JSON. `status: unsupported` records the unfavorable judgment and does not authorize submitting that draft; correct the actual claim or answer before preparing a changed candidate. The CLI reports `status: unavailable`, `reason` and `detail` on failure. Correct the named missing/stale binding, source or schema only when a dependency of work that the human user's instructions authorize requires it. A prepared candidate remains reusable only while its draft, sources and binding match. Changed draft/source content requires a new preparation and review of affected claims plus the complete answer. Preserve immutable judgments, supported original proof and original observation times. An unchanged failure does not trigger another submission or running the work again.

When Core code returns `remaining-work-required`, the response model follows [Authority and response route prerequisites](#authority-and-response-route-prerequisites) for the same input and selection. If the draft, bindings and sources still match, it resumes the interrupted preparation or recording step. It keeps the original candidate reference when recording a pending judgment.

An explanation review can cover a report of test results without a completion block. It records the model's judgments about the statements and the whole answer. It does not register a criterion-by-criterion completion assessment.

## Completion blocks

The response model uses the same format on every host. Give each independently judged claim its own entry. Put `claim`, `criterion`, `evidence` and `verdict` on separate lines. A bare `pass` or `fail` reports whether the result met the criterion. A claim that a test failed can have a `supported` judgment when the original output shows that failure. A skill invocation or the model's report of one does not establish a result or determine whether Core accepts a claim.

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

## Proof bytes and time

Keep exactly one nonempty top-level `- evidence:` section in new proof. Core code reads the exact source-reference text from it; nested claim evidence cannot substitute. Missing, empty, duplicate, ambiguous or placeholder evidence remains rejected.

Supply the original raw timestamp through `--verified-at`; Core code retains that `verified_at` as audit data. Do not add or refine a timestamp in unchanged proof.

## Deliver

Updating only the declaration preserves the recorded review when the input, route boundary, selected criteria, original sources and answer remain unchanged. The model does not repeat the judgments or execute the work again merely to update the declaration.

For each new input the model judges the complete draft against that input and its interpretation, even when it reuses an unchanged claim review. The model selects a supported review for this input. A candidate ID identifies a draft. Only `response_reference` identifies the recorded whole-answer judgment.

In Claude Code or Codex the response model writes the unchanged reviewed text again in the host's final answer channel. The receipt identifies the recorded judgment and contains no answer body. The model adds no separate review report to the text.

Stop never selects, replaces or resubmits an answer. The host signals the end of the turn. Core code checks the recorded judgments and produces a separate notice.

The response model retains a recording-only error. The error neither blocks Stop nor requests resubmission of the answer. For an explanation, Core code's Stop script first checks reviews for the input and selected work the response model is answering. When those reviews cover a different answer, Stop reports the text mismatch even if a review for earlier work matches the delivered text. For a completion or partial completion block, Stop checks the recorded proof against the selected work and its current acceptance criteria.

For comparison only, Core code treats LF and CRLF alike and ignores empty lines at the beginning and end of the answer. It preserves quotation marks, indentation, trailing spaces in prose and code, and internal line breaks. A completion or partial completion block permits blank lines between its marker and first field and trailing ASCII spaces or tabs on field lines. Core code retains the reviewed text and its digest.

For both kinds of answer, Core code first matches the complete delivered text to an original draft within the eligible reviews. If the exact draft belongs only to a different selection on this input, Stop rejects the match. Otherwise, when no original matches, Core code may use the comparison above to identify a single draft. If several drafts remain, the response model must resolve the ambiguity before relying on a review.

Stop reads the stored judgments for the identified draft. File edits and deletions cannot resolve conflicting judgments or erase a rejection. Stop does not reopen evidence files or authorize reuse. To apply a review to current work, the caller uses Core's current review lookup and the model evaluates the affected claims.

Do not invoke Stop to obtain a read-only status. For the definition of a current acceptance criterion, use the `session_intent_ledger.py --read-state --pointer /acceptance_criteria/<index>` procedure with the current session metadata. Reuse supplied host events when available; a new delivery lookup requires an inspection task that the human user's instructions authorize.

## Recording-only failures

Preserve the original proof of the work after a binding or recording failure. The response model first identifies whether the missing record prevents a required claim or a dependent task that the human user's instructions authorize. If it does not, retain the recording gap without another command or user-facing repair response. An unmet required recording condition stays unresolved.

When a required dependency needs correction, repair only that record: task-router for the current response route, Core code assessment for a per-claim judgment. Retain the original CLI result and reference. An identical unchanged failure suspends that attempt until a relevant state change. Do not fabricate origin, permission, admission, approval, run state or source authority.

If additional task files are prohibited, use stdin or runtime scratch that the human user's instructions and the project instructions do not prohibit and the host's permission rules allow rather than creating them.

Systematic-debugging owns [incident accounting](../../systematic-debugging/SKILL.md#incident-accounting-and-continuation); verification-before-completion owns [useful checks](../SKILL.md#evidence-selection-and-stop-gate); boundary-contract defines what the human user's instructions authorize and how the response model records its boundaries. Recording-specific suspension does not reset those limits.

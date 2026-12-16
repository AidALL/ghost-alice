---
name: verification-before-completion
description: Before an action or check whose result will support a recorded response review, selects evidence. Checks new completion, fix, success, verified-status and material recommendation claims against their acceptance criteria and decides whether to reread evidence.
compatibility:
  - "Python 3.11+ standard library"
---

# Verification Before Completion

A delegate reviews its assigned evidence and returns the result to its parent. The response model applies task-router to select the work and reviews the answer before sending it. The host displays it.

The response model decides [what to record](#what-to-record) before it [selects evidence for the first execution](#retain-evidence-on-first-execution). It also applies this skill before a new completion, fix, success, verified-status or material recommendation claim and before rereading an artifact to support a claim. A printed success label, another agent's report or a completion or partial completion block is not proof.

## What to record

The response model identifies each result the human user or project instructions require. Recording or reporting work alone requires neither a completion block nor a recorded review of the chat answer.

- Work result or review of a separate deliverable. Record the findings, evidence and limits where requested. Cite an existing entry there if it already contains those details for the requested run or revision. Otherwise update the record. Keep review notes distinct from the content reviewed.
- Evidence for the reader. Report criteria, observations, verdicts and limits once in the requested form. A table of results alone is an ordinary answer.
- Outgoing chat answer. If the instructions require a recorded review of the final chat text, the model uses Core to record its judgments. For a text review alone, use the explanation procedure without a completion block.
- Completion or partial completion block. Include a [block](#completion-check-format) only when the human user or applicable project instructions require one. The model records its review of the whole answer, including that block. If the block covers all requirements, submit it alone. Include other required content, such as key changes, without repeating the findings. Neither prose nor a quoted example satisfies a required block.

Quote examples as inline code or inside a closed code fence. If uncertainty about the record or its destination changes the next action, follow the common contract's Session Intent question rule.

## Acceptance criteria and claim scope

Extract the requested result and accepted constraints from what the human user wants and the active contract. Compare the proposed result with the original sources and required acceptance criteria, including how the verified parts support the whole requested outcome. Reconsider a selected reference or interpretation when contrary evidence challenges it; do not rewrite the source or the acceptance criterion that the human user set to make the result pass.

For each proposed claim, identify the acceptance criterion, checked target and failure context, observation method, source locator and original verification time. Distinguish source conformance, executable regression, installed-copy delivery and behavior in an ongoing conversation. Evidence for one stage supports only that stage. A source edit or installation does not demonstrate behavioral improvement; a case passed by both baseline and candidate does not establish that the candidate caused improvement.

Honor the acceptance criteria the human user agreed to for an issue's disposition. If the human user agreed that a historical issue counts as resolved when a selected current check does not reproduce it, judge that acceptance criterion rather than inventing a universal-reliability requirement.

A verdict you endorse is your claim, including a reviewer's verdict. A new absence claim requires a search that could find the missing object; reuse an earlier search only when its target and acceptance criterion remain unchanged. Severity and confidence never replace evidence.

## Verify-or-reuse gate

Before inspecting an artifact again, apply [references/verify-or-reuse.md](references/verify-or-reuse.md).

## Evidence selection and stop gate

Before a discretionary check, the response model identifies the unresolved acceptance criterion or competing explanation, why the method distinguishes the alternatives, and which attainable outcomes would change a specific next action or the judgment of an acceptance criterion. If no outcome can change that decision, do not run the check. For stochastic repetition, define the uncertainty, sampling rule and stopping condition before repeating.

Mandatory checks are those that the human user or the project instructions require; they remain required. A check that a skill lists is required only when its outcome can change the next action or the judgment of an acceptance criterion. An unavailable required observation leaves its acceptance criterion unresolved. An inconclusive check supplies no pass or fail verdict on the work, although it consumes the resources used to run and record it.

Use content or behavior for semantic claims and hashes or provenance for identity, integrity, drift, merge safety or reproducibility. Hash equality cannot establish behavior. A successful result already returned in this turn can supply fresh evidence. While that evidence still applies, run a further check only for an acceptance criterion it does not cover.

When an already-executed action has an unknown outcome, inspect the affected result through a bounded observation instead of automatically executing the action again. Required work that has not run still needs its actual execution. Preserve unchanged valid proof with its original source and time.

Systematic-debugging defines [incident accounting and continuation](../systematic-debugging/SKILL.md#incident-accounting-and-continuation). Boundary-contract owns authority and resource boundaries.

## Finalization sequence

For a status question, identify the work the user means. If the supplied context lacks the outcome, follow the input or work reference to the original result. If only a prior answer remains, attribute its report to that answer. A claim about the current state needs evidence that still applies.

In either path the response model checks each claim against its acceptance criterion and actual evidence, then judges the whole answer against the human user's objective and constraints. It reports failures, unresolved criteria and limits in the requested form. A failed test supports an accurate report of failure. An unrun test remains unverified.

The response model checks statements about follow-up against its current decision under session-intent-analyzer's `references/ledger-schema.md`, section Core Response Projection. If the decision changes, follow task-router.

- Recorded response review. When [What to record](#what-to-record) requires one, follow [Prepare and record the response review](references/response-review.md#prepare-and-record-the-response-review) and [Deliver](references/response-review.md#deliver). This includes every answer submitted with a completion or partial completion block.
- Ordinary answer. The model sends the answer once through the host's final answer channel without response review files, review calls or completion blocks. If the user requested only a path, return just that path after recording the requested findings. Report any failure to record them. A quiet Stop supplies no evidence of success.

## Retain evidence on first execution

When later work needs an original result, the response model preserves the result, exit status, source locator and verification time within the granted permissions. For a recorded response review, follow [Select original sources](references/response-review.md#select-original-sources) before execution.

The response model never reruns an action solely to capture or register its result. A storage failure alone does not invalidate an observation. If the original result is lost or incomplete, the model states the gap and applies [verify-or-reuse](references/verify-or-reuse.md) to the affected observation.

To record proof, follow the review reference's [Proof bytes and time](references/response-review.md#proof-bytes-and-time).

## Completion-Check Format

For a required block, use the [block format and examples](references/response-review.md#completion-blocks). List all `acceptance-criteria` and connect each claim to its criterion, evidence and verdict in `claim-evidence-map`. Use `[completion-check]` with `unverified: none` or `[partial-check]` with a reason for each unresolved criterion in `unverified`.

## Verified Flaw Propagation

For a flaw in the requested deliverable that the response model verified against evidence, apply [Verified Flaw Propagation](references/verify-or-reuse.md#verified-flaw-propagation).

## External evidence and evaluator requirements

For a material external tool or platform claim, apply [references/external-tool-evidence.md](references/external-tool-evidence.md), including its specification/runtime distinction, source locators and explicit exemptions.

Before claiming a result that adversarial-verification reviewed at level-3-high-stakes, or claiming external governance absorption or evaluator-candidate promotion, apply [references/evaluator-artifacts.md](references/evaluator-artifacts.md). Missing or rejected required evaluator proof blocks that claim or promotion.

## Failure modes and partial continuation

A changed diff is not proof of a fix; lint is not proof of a build. [references/verification-detail.md](references/verification-detail.md) gives examples for specific acceptance criteria.

While supported work that the human user's instructions authorize remains, report partial status in commentary and continue it. Stop dependent work for an explicit stop from the human user, a missing required decision only the human user can make, exhausted resources or an unavailable prerequisite, and report that precise limitation.

Before finalizing, verify that every claimed result has an acceptance criterion and evidence, every unresolved required acceptance criterion remains visible, no claim exceeds its checked stage, and no unchanged action ran again merely for recording.

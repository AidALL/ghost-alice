# Ghost-ALICE Core Architecture

[🇺🇸 English](architecture.md) | [🇰🇷 한국어](architecture_ko.md)

Ghost-ALICE Core is the collection of how the generative backend works under this philosophy: the common contract, the skills, and the Core code (hooks, ledger and context gateway). An adapter translates Core for one host, such as Claude Code or Codex: the instruction template, hook event names, transcript format and configuration. The host runs the generative backend and its tools, and the response model follows Core's instructions, performs the work that the human user's instructions authorize and judges its results. The [design philosophy](https://github.com/AidALL/ghost-alice/wiki/Design-Principles) makes the human user's purpose the standard for judgment; agreement between procedures or records alone does not prove success.

## Structure and boundaries

Claude Code and Codex own their conversation histories and display the response model’s answers. The host sends the Stop event after the model submits its answer. Core checks the answer text supplied in that event, identifies declared follow-up work and returns a separate result.

```mermaid
flowchart TB
  subgraph GA["Ghost-ALICE"]
    C["Core: how the generative backend works under this philosophy<br/>common contract, skills, Core code"]
    AC["Claude Code adapter<br/>instruction template, hook events, transcript format, settings"]
    AX["Codex adapter<br/>instruction template, hook events, transcript format, config"]
  end
  subgraph OUT["Outside Ghost-ALICE, behavior not guaranteed"]
    HC["Host: Claude Code"]
    HX["Host: Codex"]
    BC["Generative backend: Claude"]
    BX["Generative backend: GPT"]
  end
  U["Human user: objective and authority"]
  AD["Add-on"]
  C -->|translated for Claude Code| AC
  C -->|translated for Codex| AX
  AC -->|installed into| HC
  AX -->|installed into| HX
  HC -->|model requests| BC
  HX -->|Model requests via the gateway when registered or directly otherwise| BX
  U -->|input| HC
  U -->|input| HX
  HC -.->|Registered add-on events| AD
  HX -.->|Registered add-on events| AD
```

Core and the adapters are Ghost-ALICE; the hosts and the generative backends are not. Ghost-ALICE therefore cannot guarantee how either one behaves; it instructs and records within the limits they expose. The user and the add-ons also stand outside. Core code's context gateway runs only on macOS. After the user registers it with the [registration command](docs/getting-started/installation.md#python-contract), it relays Codex's model requests; without that registration, Codex sends them directly to the generative backend. Host formats that still sit in Core code, such as Codex configuration, Claude tool names and the Codex patch format, belong to the adapters. The wiki's [design principles: structure boundaries](https://github.com/AidALL/ghost-alice/wiki/Design-Principles#structure-boundaries) explains why each boundary sits where it does.

## Responsibilities and flow

Each participant makes different decisions during a request.

| Participant | Responsibility |
| --- | --- |
| Human user | Supplies the objective, constraints and authority. |
| Response model | Follows Core's instructions: on each input, interprets what the human user wants, selects and performs work, compares claims with originals, then judges the complete answer. |
| Adapter | Translates Core's instructions, hook events, transcripts and configuration for its host. |
| Host | Executes tools, enforces permissions, constructs model requests, displays answers and manages conversation history. |
| Core code | Records inputs under the [host's intake rules](session-intent-analyzer/references/ledger-schema.md#canonical-intake-provenance). It binds the model's work selection to the input the model chooses to answer. For a recorded response review, it also binds the draft, source references and both judgments to that selection. |

The host displays the user's words (`user-said`). The response model shows its interpretation (`interpreted-as`) so the user can correct it while work proceeds. [Session Intent](platforms/common-governance.md#session-intent) sets the timing. The [intent procedure](session-intent-analyzer/SKILL.md) identifies the input to record.

~~~mermaid
flowchart TD
  U["User writes the request"] -->|user-said| H["Host displays the text and supplies it to the model"]
  H -->|Request and instructions| I["Model identifies the request's objective, constraints and acceptance criteria"]
  H -->|Model recognizes a correction| C["Model stops conflicting actions and reports prior<br/>conflicting changes to the user"]
  C -->|Reconsider only affected decisions| I
  H -->|Prompt sent to the input hook| E["Core records receipt and stores the text by input ID"]
  I -->|Interpretation in context| Q{"Do reasonable readings imply different next actions?<br/>Does a decision still require the user?"}
  Q -->|Either| K["Model explains the consequences of the options<br/>or assumption and asks the user"]
  K -->|User's reply| H
  Q -->|Neither, model submits the target input ID<br/>and its new or changed interpretation| L["Core tries to record the interpretation<br/>for the input the model named"]
  E -.->|Receipt for the named input| L
  L -->|Write result| V["Model shows the user its interpretation in one line<br/>and reports any recording failure"]
  V -.->|User volunteers a correction| H
  V -->|On input or revision conflict, check the relevant record| I
  V -->|Write succeeded or work independent of failed storage| M["Model selects authorized work and acceptance criteria"]
  Q -->|Neither, no interpretation update needed| M
  M -->|Model submits the selection for this input| B["Core records the selected units and criteria<br/>with any follow-up the model declares"]
  B -->|On revision conflict, inspect the change| M
  B -->|Registered selection and ledger revision| A["Model performs the authorized work"]
  M -->|No registration needed| A
  A -->|Tool request if needed| T["Host enforces permissions and runs allowed tools"]
  T -->|Result or refusal| A
  A -->|Findings| F(["Model drafts the answer"])
~~~

After showing the interpretation, the model proceeds within the user's permission without waiting for a reply. Silence grants no authority. If the user adds “do not edit the originals” during a calculation, the model stops any conflicting edits and can continue reading the figures. If it has already edited an original, it reports what it changed. Even when the interpretation stays the same, the model uses the new request's ID when registering work for that request.

If an input ID fails to match, the model checks the relevant receipt. If Core rejects an interpretation update or registration because the revision is stale, the model inspects the changes and reconsiders only the affected decisions. A storage error blocks only work that depends on the missing record.

The model checks the draft against the user's applicable words for omissions or distortions of requests, prohibitions and corrections. It uses the interpreted objective, constraints and acceptance criteria to judge whether the answer delivers the requested result. It uses the wording already in context and [retrieves a specific input](session-intent-analyzer/references/ledger-schema.md#routing-input-and-selective-lookup) only if the exact text is needed and missing. The arrows below show the inputs to decisions and the order of handoffs. The model can use information it already has without a tool call.

~~~mermaid
flowchart TD
  F(["Answer draft"]) -->|Review target| R{"Do instructions require a recorded review of the final answer,<br/>or does the draft contain a completion or partial completion block?"}
  R -->|Yes| A["Model accounts for results it can obtain now<br/>and registers the selection and follow-up decision<br/>with Core only if missing or changed"]
  A -->|Current input and selection| B{"Has the model declared the follow-up<br/>needed in a later call?"}
  B -->|No known action, decision depends on<br/>a result unavailable now| T["Model tells the user which result it needs<br/>and defers review and delivery of this draft"]
  B -->|Yes, actions including required later checks,<br/>or an explicit empty list| P["Model submits the full draft and evidence references to Core"]
  P -->|Core returns candidate and claim references| J["Model checks claims against evidence"]
  R -->|No| J
  J -->|Claim judgments| W["Model judges the complete answer"]
  F -->|Full draft| W
  U["Applicable user instructions"] -->|Requests, prohibitions and corrections| W
  I["Model's interpretation"] -->|Objective, constraints and acceptance criteria| W
  W -->|If recording is required, the model submits<br/>the candidate reference and its judgments<br/>on each claim and the whole answer| C["Core records both judgments<br/>and returns a receipt to the model"]
  C -->|unsupported| X["Model corrects errors or omissions and narrows<br/>conclusions where evidence falls short"]
  W -->|No record required, correction needed| X
  X -->|Revised text| F
  C -->|reviewed| D["Model resubmits the unchanged reviewed text in the final channel"]
  W -->|No record required, answer supported| O["Model submits the answer once in the final channel"]
  O -->|Answer| H["Host displays the answer and manages history"]
  D -->|Answer| H
  H -->|Stop event and available turn data| S["Core checks the input and registration and reads declared follow-up<br/>If the host supplied text, Core checks applicable reviews and verdicts"]
  S -->|When a notice is due and visibility permits| N["Hook runner returns the notice separately to the host"]
~~~

The model decides [what to record](coding-convention/verification-before-completion/SKILL.md#what-to-record) before starting the work. A results table or review of a separate report alone does not require a review record of the chat answer. The model includes a completion or partial completion block only when the user or project requires it.

The model judges the answer. Core records the judgments. A receipt marked `reviewed` means the model supported each claim and the whole answer. The receipt has no body, so the model submits the same text again to the host. For `unsupported`, the model corrects the affected parts and reassesses the affected claims and the whole answer. A [recording error](coding-convention/verification-before-completion/references/response-review.md#prepare-and-record-the-response-review) alone calls for neither rewriting the draft nor repeating the work.

For registered work, the response model updates the [follow-up declaration](#necessary-work-declaration) if its decision changes before delivery. A change to the declaration alone preserves the review.

Stop does not infer review obligations from prose or restore or replace the answer. Without a supplied answer, it skips the text comparison and can still report follow-up work for the identified input and selection.

The model chooses the next judgment target: micro for an individual result, meso for a subtask or mapping, macro for the integrated outcome and dependencies, or meta for necessity or premise. The task complexity level follows from the work's verification burden; whether the evidence supports full or partial completion is a separate judgment. A mismatch starts investigation; it does not identify the cause. Unresolved conditions prevent their dependent claims or actions while independent work that the human user's instructions authorize can continue. The wiki page [Verification and Evidence](https://github.com/AidALL/ghost-alice/wiki/Verification-and-Evidence) describes these decisions.

## Hook calls

The host runs the registered command of each Core hook and add-on hook through the hook runner, `_shared/hook_profile_gate.py`, which writes each call to the hook log `~/.ghost-alice/session-logs/<host>/<session>/strict-hook-output.jsonl`. When that write fails, the runner records the failure in the retention failure record `~/.ghost-alice/state-retention-failures.jsonl` when it can, and passes the hook's output to the host as usual. Each registered command carries an installation binding, the value that names the installation's locations, including its ledger root. The figure follows one call of an enabled Core hook whose binding is valid. For an add-on hook, the runner takes the same steps and runs the add-on's own script, which is outside Ghost-ALICE, in place of the Core hook script.

```mermaid
sequenceDiagram
  participant H as Host
  box Ghost-ALICE
    participant R as Hook runner
    participant C as Core hook script
    participant L as Hook log
  end
  participant M as Response model

  Note over H: A registered event occurs
  H->>R: Run the registered hook command with the event JSON
  R->>R: Check the hook command: no command substitution, newline<br/>or shell control operator, an allowed program, and a ledger root<br/>equal to the one the installation binding names
  break The command check fails
    R->>L: The refusal and its reason
    R-->>H: Exit code 126 without running the hook script
  end
  opt Claude Code PreToolUse or Stop
    R->>R: Record in the intent ledger the inputs whose transcript rows carry<br/>the host's human-origin markers, from the Claude Code transcript<br/>A failure is recorded in the ledger, or else in the hook log, and the hook still runs
  end
  R->>C: Run the Core hook script with the event JSON
  opt The script needs a ledger record or a source binding check
    C->>C: Read or write the intent ledger,<br/>or check a source's binding to the current input that Core code recorded
  end
  opt The Core Stop script
    C->>C: Build one stop_notice from any supplied answer and the applicable follow-up declaration<br/>Include the notice text as systemMessage when state is notice
  end
  C-->>R: Output, diagnostics and exit code
  R->>R: Keep only the fields the host accepts<br/>Remove block, stop and permission-decision fields<br/>Report block, stop, deny and ask in systemMessage
  R->>R: Apply the agent visibility profile to the user-facing output
  opt Claude Code PreToolUse or Stop, the runner could not find the host's human-origin markers on an input's transcript row, has not warned about that cause in this session, and the output can carry the warning
    R->>R: Add a systemMessage warning that the response model's interpreted-as record,<br/>response-route and completion records wait for the next input<br/>whose transcript row carries the host's human-origin markers
  end
  R->>L: The hook's original output, diagnostics and exit code,<br/>the visibility decision and the user-facing output
  R-->>H: Output for the host and an exit code<br/>(exit code 2 becomes 1, and a command registered with || true returns 0)
  H->>H: Read the fields its return protocol supports<br/>from the hook response
  opt The response carries systemMessage, and the host supports it for this event
    H->>H: Show systemMessage to the user
  end
  opt The response carries a context field the host supports for this event
    H->>H: Add the context to the model request
  end
  opt The host invokes the response model
    H->>M: Model input assembled for this invocation
    M-->>H: Answer or tool call request
  end
```

The Core Stop script produces one structured result (`stop_notice`) for each invocation and returns `continue: true`. It sets `state` to `notice` if a recorded judgment lacks support for a claim, the check finds an issue, a partial completion leaves a criterion unresolved or the model declares at least one follow-up item. It then returns the result’s text in `systemMessage` for the runner to process. Otherwise it sets `state` to `quiet` and omits the display text. A routine explanation can be quiet without a recorded review. If a code fence never closes and no completion block precedes it, the checker treats a sample completion block inside the fence as a completion block.

The notice uses English labels. It quotes up to 160 characters of each unsupported claim and gives the reasons for unresolved criteria. It lists only the work the model declared on the current route, with its reasons and the information needed next. The following example includes an explicit empty declaration.

```text
Ghost-ALICE Stop notice: the recorded review does not support 1 of 2 claims.
- Not supported (criterion c2): the report was checked
- The response model declared that no follow-up is needed in a later call.
```

The Stop script omits the remaining work line when the current registration has no declaration or when the script cannot verify the route. In both cases the script records `remaining_work.declared` as `false`. Only when the script cannot verify the route does it also record the reason in `remaining_work.route_binding` (`missing`, `invalid` or `stale`). It never carries over a declaration from another route.

When the response model explicitly declares an empty list on the current route, the script records `remaining_work.declared` as `true` and `remaining_work.items` as `[]`. The empty list alone does not trigger a notice. When the script displays a notice for another reason, it adds that the model declared no follow-up necessary in a later call. The notice still lists any unresolved criteria.

When the user submits question A, the input hook asks Core to record receipt. The response model decides to answer A and sends its ID to Core. The ledger writer records A as the input the model is answering (`answered_input_event_id`). If the input hook then records receipt of question B alone, the latest received ID (`latest_input_event_id`) becomes B and the model's target remains A. Once the model names B as its target, Core compares only B's records at subsequent Stop calls. Stop leaves both IDs unchanged.

The Stop script uses only the final answer the host sends in this Stop event. It checks `last_assistant_message`, `lastAssistantMessage`, `prompt_response` and `promptResponse` in that order and passes the first nonblank string unchanged to Core. Without that text, Core computes no answer digest and looks up no answer review. The script can still report follow-up work the model declared if Core can identify the input and work under the rules below. The Stop script never searches the transcript for an answer. The Claude Code hook runner separately links user inputs to transcript rows.

Core starts the comparison with the single input the model named. Matching turn IDs in the input record and Stop event give `comparison_scope` the value `turn`. If the IDs differ or only one side supplies an ID, Core attaches no review or follow-up declaration. When neither side supplies a turn ID, Core compares records only for the named input (`input`). If the latest received ID differs, that input and work must have a recorded review matching the supplied text. Identical replies to two questions cannot identify which turn ended. When Core cannot establish a comparison scope, it returns `null` for that field.

For an input comparison, the comparison function reports whether a newer input has arrived (`earlier_input`). If a notice is due, the Stop script names the selected input, identifies it as earlier when appropriate and states that the turn is unconfirmed. The notice describes what the recorded review establishes about the matching draft. The script leaves the answer unchanged.

The native script assigns an `observation_id` to each call. The result identifies the input Core compared (`input_event_id`), the registration of selected work (`registration_sequence`), the digest of the observed text (`body_digest`) and the recorded whole-answer judgment (`response_reference`). Core leaves unknown references unset. Stop reads the stored judgments and follow-up declaration without opening cited files or reconstructing tool activity. Editing or deleting a file leaves past judgments intact.

`context_status` describes access to the input and route records. `state` governs the script’s notice text. A quiet result alone proves neither review success nor readable records. The runner tries to append the original script output and the output for the host to one hook log row. Even if the write fails, the runner returns the host output. A missing log row leaves the observation unknown to a later reader. A recorded output cannot prove that the host displayed it.

The installer registers add-on hooks only for SessionStart and PostToolUse. The runner neither asks an add-on to repeat the check nor passes it a shared file. A future consumer would need the structured result for the specific invocation. Stop does not change the answer, grant permission, schedule work or request another model invocation.

```mermaid
sequenceDiagram
  participant H as Host
  participant R as Hook runner
  participant C as Core Stop script
  participant A as Core comparison function
  participant L as Intent ledger
  participant G as Hook log
  H->>R: Stop event
  R->>C: Pass the event to the registered script
  C->>A: Pass session and turn identifiers and the supplied final answer or null
  A->>L: Request the intake record for the input the model named
  L-->>A: Input ID and comparison fields or no record
  opt An intake record exists with matching turn IDs or with neither side supplying a turn ID
    A->>L: Request the selected work and declared follow-up for the named input
    L-->>A: Registration or lookup status
    opt The host supplied a final answer and a review comparison is needed
      A->>L: Request a review matching this answer for the input and selection
      L-->>A: Recorded review or lookup status
    end
    A->>A: Without turn IDs after a newer input, attach earlier records only if the review matches
  end
  A-->>C: Return comparison scope, references and findings
  C-->>R: One stop_notice with comparison scope, continue true and optional systemMessage
  R->>R: Select host fields and apply visibility settings
  R->>G: Attempt to append script and host outputs in one row
  R-->>H: continue true and any permitted systemMessage
```

## Response boundary

Before delivery the response model finishes the authorized work it can do now and reports the supported result and any unresolved conditions. It recommends any necessary follow-up that can proceed now and explains why it is needed. The [remaining work declaration](#necessary-work-declaration) also covers necessary work waiting for a prerequisite. An unresolved criterion alone does not identify a next action. An empty declaration does not establish completion.

```mermaid
flowchart TD
  R["The response model performs authorized work and assesses the results"] --> C["For registered work, the model updates follow-up if its decision changed"]
  C --> N{"Can a necessary follow-up proceed now?"}
  N -->|No| A["Report the supported result and unresolved conditions"]
  N -->|Yes| B["Also recommend the action, explain why and identify the information needed next"]
  A --> D["Host displays the answer and handles any Stop notice separately"]
  B --> D
```

A later prompt that the host delivers under the user role starts the next model invocation; Core code schedules none. In that invocation, the response model rechecks the current objective, original criteria and constraints before selecting work.

## Context and original evidence

Use existing originals through their source locations. Preserve a separate body only when a required comparison or recovery depends on it and its original may change or disappear. Long passages, answers and tool results are retrieved when their contents are needed. Ghost-ALICE selects information for the recipient's current decision. Once that decision is made, later handoffs carry the current conclusion, uncertainty, unresolved work and source locations. Current summaries replace obsolete summaries. The audit history stays in separate records for the period each record's rule sets: [Runtime State Retention](docs/reference/repository-structure.md#runtime-state-retention) lists the rules.

```mermaid
flowchart LR
  U["Purpose and unresolved conditions"] --> D["Select information"]
  O["Original sources"] -->|Needed content| D
  R["Conclusions and source references"] --> D
  D --> M["Response model: compare and judge"]
```

Healthy hooks supply current receipts and changed decision-relevant conditions. The common contract and owning skills supply procedures; hooks do not repeat their bodies. Review preparation and recording return references rather than echoing the submitted answer. The complete answer remains available for an explicit later comparison.

The host independently retains conversation history and builds model requests. Selecting a concise Ghost-ALICE handoff does not remove earlier native messages. Prompt caching, compaction and lower token counts do not by themselves demonstrate that obsolete source bodies have been excluded. Usage observations and native display checks establish only what their original records show.

The context gateway applies supported explicit content choices at the server boundary. When actual continued work requires changing the input representation of used material, the model compares that material with the next decision. It does not predict a lifetime or add a judgment call to every lookup. Core code authenticates the native session, current input and original material independently of work authority. The gateway substitutes explicitly judged bodies with conclusions, unresolved conditions and an original retrieval reference when the protocol supports that change. It preserves needed or unjudged general source bodies and sends server answers unchanged. Original history remains available for explicit retrieval.

The [native context procedure](https://github.com/AidALL/ghost-alice/blob/main/_shared/context_lifecycle.md#apply-and-observe) owns when the gateway may substitute a body in the request and when it may ask the model server to clear whole tool results. The [session gate notes](docs/policies/session-gate-matrix.md#notes) list source edits, installed bytes and native execution as separate claims.

The gateway records why it leaves a request unchanged: no authenticated supported input change, a failed read, or an unexpected processing error. In each case it forwards the original request. Selection only removes material, so a selection the gateway cannot complete never stops transmission. A request from outside the installation scope or for an endpoint without reduction support also goes upstream unchanged. The gateway returns HTTP 404 for a request whose provider path is not in its configuration. The gateway lets its HTTP transport, Python's `urllib`, follow a redirect from the model server whose target stays in the provider's origin and is unambiguous, under `urllib`'s rules for each status and method, and sends the native client's headers and credentials only within that origin. When `urllib` does not follow such a redirect, as for status 307 or 308 to a POST request, the gateway passes the redirect to the native client with its location resolved to an absolute URL against the URL of the request that received it, so the client cannot resolve it against the loopback address. When a redirect target leaves the provider's origin, switches from HTTPS to HTTP or is ambiguous, or the gateway cannot reach the model server, the gateway returns HTTP 502 with the reason in the provider's error format; it neither follows that redirect nor passes it to the native client. Successful upstream response bytes reach the native client unchanged. launchd, the macOS service manager, does not restart the gateway service after it exits, so requests sent through the gateway fail until the service starts again. When the gateway cannot save a request's usage record to the usage-record file, it records that failure in the retention failure record when it can, and forwards the request.

Installation preserves the listener binding, confirms service shutdown before replacing files and enables the provider after readiness. A failed candidate is recovered from preserved artifacts and service state.

```mermaid
flowchart LR
  P["Retrieval purpose"] --> M["Model: read and judge remaining need"]
  M --> C["Core code: authenticate the post-use judgment"]
  H["Native history"] --> A["Context gateway"]
  C --> A
  A -->|Supported selected input| S["Model server"]
  A -->|No authenticated supported change, or a read or processing failure: original request, with the reason recorded by the gateway| S
  S --> D["Native answer display"]
  O["Original locations"] -->|Explicit retrieval| M
```

When resuming work, the response model uses the instructions already in context. If it needs missing wording, it [requests an input or a passage in the same session](session-intent-analyzer/references/ledger-schema.md#routing-input-and-selective-lookup). It can request several passages together. Core returns each requested input once in receipt order, marks gaps and identifies where each passage belongs. The model places corrections before or after the instructions it already has, checks the relevant work record or observation and decides how to proceed.

## Evidence and native delivery

The model identifies [what the user or the project instructions require it to record](coding-convention/verification-before-completion/SKILL.md#what-to-record). Suppose 12 tests passed and two did not run. If the user requests a report and a chat summary, the model records the results and evidence in the report and states both counts once in chat. The model checks its summary against the results. Stop cannot tell if that summary wrongly says all 14 passed.

If the user or the project instructions require a recorded review of the outgoing chat answer or a completion or partial completion block, the model submits the complete draft to Core. If the block covers all requirements, it stands alone. The model includes any other required content in the same draft and sends both judgments with the candidate ID. Core records them and returns a receipt without the draft. Neither Claude Code nor Codex displays an answer from that receipt. After a supported review the model writes the same text in the host's final channel. If the wording changes, Stop can report a discrepancy in the text the host supplies but cannot prevent its display.

In both cases the model checks each claim against the original evidence and judges the complete answer against the user's objective and constraints. For a recorded review Core checks ownership, input bindings and the sources for new supported judgments. Only the model judges what the evidence means. Stop neither supplies missing judgments nor schedules another task.

The [verification procedure](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/SKILL.md) owns evidence selection and completion claims. Its [response review procedure](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/references/response-review.md#prepare-and-record-the-response-review) owns the recording handoff. Other documents refer to that procedure rather than duplicating its commands.

Supported results retain their original evidence, verification times and correction links. A changed relevant target or criterion, a contrary observation, a recheck that the human user explicitly requested or a materially broader claim reopens only the affected evidence. A recording or delivery defect does not justify replaying unchanged business work. The response model may deliver an accurate partial answer as its answer while required work remains incomplete. The wiki page [Focus and Recovery](https://github.com/AidALL/ghost-alice/wiki/Focus-and-Recovery) describes unresolved conditions and the model's next judgment.

## Necessary-work declaration

The model registers its selection for the input it is answering. It declares known follow-up or an explicit empty list if no later action is necessary. When only the result of a pending check can settle the question, the model [submits that fact](session-intent-analyzer/references/ledger-schema.md#the-response-models-declared-remaining-work). Core records the new selection without a declaration. If the turn ends here, Stop cannot attribute the preceding selection's follow-up to this one.

For example, if the user requests a report next time and a second check only on failure, the model lists the report immediately. If the check fails, the model updates the list to include both actions. A new review requires a declaration before preparation and first recording. Repeating an identical recorded judgment returns its original receipt.

The registration receipt supplies the ledger revision for an update. Core rejects replacement without the expected revision or after an intervening model decision. Intake alone leaves that revision usable. After a conflict the model consults the changed record and reconsiders the affected decision.

Core checks the input, selected criteria, boundary and source references when the response model registers the route. Stop and the route reader return the recorded declaration without opening cited files. If the model needs a cited source to resume one item, it supplies the answered input ID, registration sequence and item index to [check that item](session-intent-analyzer/references/ledger-schema.md#apis-and-cli). Core rejects a changed selection before opening any sources. A source problem affects only the work that depends on it. The model checks its authority to act separately.

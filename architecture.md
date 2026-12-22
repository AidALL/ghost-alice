# Ghost-ALICE Core Architecture

[🇺🇸 English](architecture.md) | [🇰🇷 한국어](architecture_ko.md)

[Documentation](docs/README.md)

Ghost-ALICE Core is the collection of how the generative backend works under this philosophy: the common contract, the skills, and the Core code (hooks, ledger and context gateway). An adapter translates Core for one host, such as Claude Code or Codex: the instruction template, hook event names, transcript format and configuration. The host runs the generative backend and its tools, and the response model follows Core's instructions, performs the work that the human user's instructions authorize and judges its results. The [design philosophy](https://github.com/AidALL/ghost-alice/wiki/Design-Principles) makes the human user's purpose the standard for judgment; agreement between procedures or records alone does not prove success.

## Structure and boundaries

The response model submits its answer once. Claude Code or Codex displays it and manages the conversation history. When the host includes the answer in a Stop event, Core checks any report block and asks the session ledger to store the supplied text. The host handles any notice separately and ends the turn.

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
| Core code | Records inputs under the [host's intake rules](https://github.com/AidALL/ghost-alice/blob/main/session-intent-analyzer/references/ledger-schema.md#canonical-intake-provenance). It stores the reply the host supplies and links it to the input and work selection it can verify. |
| Authorized reviewer | Checks the requested reply against the original sources and the instructions in force when the model answered. It submits its judgments to Core for that reply. |

The host displays the user's words (`user-said`). The response model shows its interpretation (`interpreted-as`) so the user can correct it while work proceeds. [Session Intent](https://github.com/AidALL/ghost-alice/blob/main/platforms/common-governance.md#session-intent) sets the timing. The [intent procedure](https://github.com/AidALL/ghost-alice/blob/main/session-intent-analyzer/SKILL.md) identifies the input to record.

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
  A -->|Findings| F(["Model identifies supported results and unresolved conditions"])
~~~

After showing the interpretation, the model proceeds within the user's permission without waiting for a reply. Silence grants no authority. If the user adds “do not edit the originals” during a calculation, the model stops any conflicting edits and can continue reading the figures. If it has already edited an original, it reports what it changed. Even when the interpretation stays the same, the model uses the new request's ID when registering work for that request.

If an input ID fails to match, the model checks the relevant receipt. If Core rejects an interpretation update or registration because the revision is stale, the model inspects the changes and reconsiders only the affected decisions. A storage error blocks only work that depends on the missing record.

The response model checks for omissions or distortions of requests, prohibitions and corrections against the user's applicable words. It uses the wording already in context and [retrieves a specific input](https://github.com/AidALL/ghost-alice/blob/main/session-intent-analyzer/references/ledger-schema.md#routing-input-and-selective-lookup) only if the exact text is needed and missing.

~~~mermaid
flowchart TD
  F["Work results"] --> J["Response model checks each claim against original evidence"]
  J --> W["Model checks the whole answer against the objective, constraints and acceptance criteria"]
  W -->|Gap| X["Model corrects errors, narrows conclusions or reports unresolved conditions"]
  X -->|Affected claims| J
  W -->|Ready to report| A["Model updates any changed follow-up decision for registered work"]
  A -->|One final answer| H["Host displays the answer and manages history"]
  H -->|Stop event| S["Stop handler checks the route and report format"]
  S -->|Notice due and visibility permits| N["Hook runner forwards the Stop handler's notice to the host"]
  S -->|Supplied text and any confirmed links| L["Core records the reply in the ledger"]
  V["Authorized reviewer"] -->|Requests a reply by reply_key| Q["Core reads that reply and its recorded context"]
  L -->|Stored reply and context| Q
  Q -->|Complete text and verified selection| R["Reviewer checks claims against sources and the reply against the goal and constraints at delivery"]
  R -->|Claim and whole-reply judgments| C["Core checks the references and records the review for that reply"]
~~~

The response model identifies [what to record](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/SKILL.md) before work begins. A report, a review of that report and a review of the chat reply can each have different requirements. The model includes a completion or partial completion block only when the user or project requires one.

If the upcoming chat reply needs a recorded review, the model [identifies the reviewer and how they will obtain the text](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/references/response-review.md). It includes the review in its [follow-up declaration](#necessary-work-declaration) and leaves the criterion unresolved until Core records the reviewer’s judgment. If the report covers that criterion, the model reports partial completion. The host ends the turn without waiting for a reviewer.

The model chooses the next judgment target: micro for an individual result, meso for a subtask or mapping, macro for the integrated outcome and dependencies, or meta for necessity or premise. The task complexity level follows from the work's verification burden; whether the evidence supports full or partial completion is a separate judgment. A mismatch starts investigation; it does not identify the cause. Unresolved conditions prevent their dependent claims or actions while independent work that the human user's instructions authorize can continue. The wiki page [Verification and Evidence](https://github.com/AidALL/ghost-alice/wiki/Verification-and-Evidence) describes these decisions.

## Hook calls

On both hosts the input hook records each nonempty prompt and its receipt in the ledger. On Claude Code, Core separately locates the transcript row for that input. This lookup never retrieves an answer for Stop. See [input records and diagnostics](docs/getting-started/troubleshooting.md#input-records-and-diagnostics) for errors.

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
    R->>R: Link queued input IDs to matching transcript rows<br/>On error, record the failure in the ledger or hook log and continue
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

The Core Stop script returns one structured result (`stop_notice`) and `continue: true` per invocation. It sets `state` to `notice` for a route or format problem, an unresolved criterion in a partial report or a declared follow-up item. It sends the notice text in `systemMessage` to the hook runner. Otherwise it sets `state` to `quiet` and omits display text. If a code fence never closes and no completion block precedes it, the checker treats a sample completion block inside the fence as a completion block.

The notice uses English labels. It gives the reasons for unresolved criteria and lists only the follow-up items the model declared on the current route, with their reasons and the information needed next. In this example the model reports a missing result and declares no later work.

```text
Ghost-ALICE Stop notice: partial completion with 1 unresolved criterion.
- Unresolved (criterion c2): The original test result is missing.
- The response model declared that no follow-up is needed in a later call.
```

The Stop script omits the remaining work line when the current registration has no declaration or when the script cannot verify the route. In both cases the script records `remaining_work.declared` as `false`. Only when the script cannot verify the route does it also record the reason in `remaining_work.route_binding` (`missing`, `invalid` or `stale`). It never carries over a declaration from another route.

When the response model explicitly declares an empty list on the current route, the script records `remaining_work.declared` as `true` and `remaining_work.items` as `[]`. The empty list alone does not trigger a notice. When the script displays a notice for another reason, it adds that the model declared no follow-up necessary in a later call. The notice still lists any unresolved criteria.

When the user submits question A, the input hook asks Core to record receipt. The response model decides to answer A and sends its ID to Core. The ledger writer records A as the input the model is answering (`answered_input_event_id`). If the input hook then records receipt of question B alone, the latest received ID (`latest_input_event_id`) becomes B and the model's target remains A. Once the model names B as its target, Core compares only B's records at subsequent Stop calls. Stop leaves both IDs unchanged.

The Stop handler checks `last_assistant_message`, `lastAssistantMessage`, `prompt_response` and `promptResponse` in order. It extracts the first nonblank string once and passes it unchanged to the read-only `assess_stop` function and the ledger writer. With no supplied text, Core skips the digest, format check and reply write. It still looks up the route and any declared follow-up. Stop never searches the transcript for an answer. The Claude Code runner separately matches user inputs to transcript rows.

Core starts with the input the model named. When the input record and Stop event have matching turn IDs, `comparison_scope` is `turn`. When both lack a turn ID, Core uses `input` only if the named input is still the latest receipt. Any notice then states that the turn is unconfirmed. If the IDs differ, only one side supplies an ID or Core cannot identify the input, the scope is `null`. Core leaves the reply unlinked and attaches no follow-up declaration.

`assess_stop` checks the registration and the format of any report block. Stop reads the follow-up declaration without opening cited files. It neither looks up nor displays judgments on earlier drafts or replies. The host's Stop event supplies no stable message ID. Two separate replies can have identical text, input, work selection and turn.

The handler assigns a distinct `observation_id` to each Stop invocation. The writer stores the supplied text in `core_reply_texts` for that host and session. A repeated native final event with the same verified evidence returns its existing key. Without that identity, equal answers can have different keys. The writer records a confirmed input in `core_reply_links` and includes the registration sequence when Core established the selection. A write failure leaves the assessment and turn ending unchanged.

The Codex adapter checks the receiving transcript, host trigger, named tool result and final message against the Stop delivery. Core keeps delegated text in `core_delegations` and host observations in `core_reply_origins`. The [trace commands](session-intent-analyzer/references/ledger-schema.md#reply-traces) expose the sending turn, request and reply separately from explicit targets. A delegated request grants no human approval. The [Aside adapter](docs/reference/project-adapters.md) can observe open inputs and completed text pairs in a selected task or new project tasks. Claude checks the native parent chain on direct text replies. Antigravity checks the terminal model step. Core records an observed pair separately from the model’s registered answer target.

The result identifies the input (`input_event_id`), work registration (`registration_sequence`), text digest (`body_digest`) and stored reply (`reply_key`) when available. Stop keeps `response_reference` and `claims` set to `null` for compatibility with existing readers. The [reviewer](#evidence-and-native-delivery) uses `reply_key` to check judgments on a particular reply.

`context_status` describes access to the input and route records. `state` governs the script’s notice text. A quiet result alone proves neither review success nor readable records. The runner tries to append the original script output and the output for the host to one hook log row. Even if the write fails, the runner returns the host output. A missing log row leaves the observation unknown to a later reader. A recorded output cannot prove that the host displayed it.

The installer registers add-on hooks only for SessionStart and PostToolUse. The runner neither asks an add-on to repeat the check nor passes it a shared file. Stop does not change the answer, grant permission, schedule work or request another model invocation.

```mermaid
sequenceDiagram
  participant H as Host
  participant R as Hook runner
  participant C as Core Stop script
  participant A as assess_stop
  participant L as Intent ledger
  participant G as Hook log
  H->>R: Stop event
  R->>C: Pass the event to the registered script
  C->>C: Extract the supplied reply once
  C->>A: assess_stop with session, turn and reply or null
  A->>L: Read the named input, selection and declared follow-up
  L-->>A: Applicable records or lookup status
  opt The host supplied a report block
    A->>A: Check registration and report format
  end
  A-->>C: Comparison scope, references and findings
  C->>C: Build the notice and assign observation_id
  opt The handler has the reply and session storage
    C->>L: record_reply_text with observation_id, supplied text and confirmed references
    L-->>C: reply_key or write failure
  end
  C-->>R: One stop_notice, continue true and optional systemMessage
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

Healthy hooks supply current receipts and changed conditions that affect a decision. The common contract and owning skills supply procedures. A reviewer who already has the complete reply can request its original selection and reviews without requesting the text again.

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

When resuming work, the response model uses the instructions already in context. If it needs missing wording, it [requests an input or a passage in the same session](https://github.com/AidALL/ghost-alice/blob/main/session-intent-analyzer/references/ledger-schema.md#routing-input-and-selective-lookup). It can request several passages together. Core returns each requested input once in receipt order, marks gaps and identifies where each passage belongs. The model places corrections before or after the instructions it already has, checks the relevant work record or observation and decides how to proceed.

## Evidence and native delivery

The [delivery and review diagrams](docs/reference/reply-review.md) show how Core links the text supplied by the host to an input and how an authorized reviewer retrieves that reply by key.

The model identifies [what the user or the project instructions require it to record](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/SKILL.md). Suppose 12 tests passed and two did not run. If the user requests a report and a chat summary, the model records the results and evidence in the report and states both counts once in chat. The model checks its summary against the results. Stop cannot tell if that summary wrongly says all 14 passed.

[Before delivery](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/references/response-review.md), the response model checks its claims against original evidence and its complete answer against the user's objective and constraints. If the user requires approval before display, the model first checks whether the host can hold the text and send exactly what the reviewer approves. If it cannot, the model withholds that text and explains the limitation. A later review cannot establish prior approval.

After delivery, an authorized reviewer follows the [response review procedure](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/references/response-review.md#prepare-and-record-the-response-review) in a separate review session or a later invocation. It uses `reply_key` to request the actual reply, the response model's recorded interpretation (`intent_at_delivery`), the work selection at delivery and that reply's recorded judgments. The ledger reader uses the original registration sequence even after another selection. The reviewer checks for rejection, conflicting judgments and damaged records. It leaves the review unresolved if judgments conflict, records are damaged or it cannot confirm the full reply, input, selection and criterion revisions. A judgment on identical wording under another key cannot settle the review.

The reviewer identifies claims by their indices in a report block or by character ranges in prose. It compares each claim with the original sources and judges the whole reply against the original objective, constraints and criterion revisions. Core checks ownership, references and sources for new supporting judgments. It records `claims` and `response` against the reply without copying its body into the candidate or judgments. A `reviewed` receipt means the reviewer supported the claims and the reply. It does not establish that every work criterion passed.

Supported results retain their original evidence, verification times and correction links. A changed relevant target or criterion, a contrary observation, a recheck that the human user explicitly requested or a materially broader claim reopens only the affected evidence. A recording or delivery defect does not justify replaying unchanged business work. The response model may deliver an accurate partial answer as its answer while required work remains incomplete. The wiki page [Focus and Recovery](https://github.com/AidALL/ghost-alice/wiki/Focus-and-Recovery) describes unresolved conditions and the model's next judgment.

## Necessary-work declaration

The model registers its selection for the input it is answering. It declares known follow-up or an explicit empty list if no later action is necessary. Only when no follow-up is known and a specific pending result determines whether any is needed does the model [submit `undecided`](https://github.com/AidALL/ghost-alice/blob/main/session-intent-analyzer/references/ledger-schema.md#the-response-models-declared-remaining-work). Core records the new selection without a declaration. If the turn ends here, Stop cannot attribute the preceding selection's follow-up to this one.

For example, if the user requests a report next time and a second check only on failure, the model lists the report immediately. If the check fails, the model updates the list to include both actions. When the user later requests a review of a delivered reply, the reviewer uses the verified selection saved with that reply, even if it had no follow-up declaration. Recording the review leaves that selection and its declaration unchanged.

The registration receipt supplies the ledger revision for an update. Core rejects replacement without the expected revision or after an intervening model decision. Intake alone leaves that revision usable. After a conflict the model consults the changed record and reconsiders the affected decision.

Core checks the input, selected criteria, boundary and source references when the response model registers the route. Stop and the route reader return the recorded declaration without opening cited files. If the model needs a cited source to resume one item, it supplies the answered input ID, registration sequence and item index to [check that item](https://github.com/AidALL/ghost-alice/blob/main/session-intent-analyzer/references/ledger-schema.md#apis-and-cli). Core rejects a changed selection before opening any sources. A source problem affects only the work that depends on it. The model checks its authority to act separately.

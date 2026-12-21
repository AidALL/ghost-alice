---
name: session-intent-analyzer
description: "Records the response model's new or changed interpretation of the input the response model is answering as its `interpreted-as` record before the first tool call of work, and reads that record when it can change the objective, constraints, work choice or whether earlier work continues."
compatibility:
  - "Python 3.11+ standard library"
  - "Ghost-ALICE _shared folder, installed beside the skill"
  - "hook-capable environments"
calls:
  - "soft:skill-evolution"
---

# Session Intent Analyzer

The common contract's Session Intent section sets when the response model records and shows its `interpreted-as: ` interpretation. This skill defines the record's fields and how to read a specific input. The response model follows task-router to select work within the applicable objective, constraints and acceptance criteria.

## The response model's interpreted-as record and references

The response model uses the information already in context. It reads the stored interpretation only when it can change the objective, constraints, continuation of authorized work, work selection or the update to record. It does not read the ledger just to acknowledge an input.

For the recorded summary and detail pointers, the response model runs `scripts/session_intent_ledger.py --root "<ledger_root>" --platform "<platform>" --session-id "<session_id>" --read-intent` with the exact values from the session metadata. Use the same coordinates with older receipts that include `state_path`. The SQLite ledger can hold the session without any JSON export. A missing export gives no evidence of a failed write. The [input references](references/ledger-schema.md#routing-input-and-selective-lookup) distinguish the latest receipt, the input the model named and the input the keywords describe. Keywords alone establish neither applicability nor completion.

The response model chooses which request to answer. When it needs that input's ID, it uses the receipt for that input or a ledger reference that identifies it. The session-start receipt has no input ID. If it needs an ID it lacks, the model runs `--list-inputs` for that session and compares the summaries and receipt order with the conversation. Equal wording alone cannot distinguish repeated requests. If the model cannot identify the receipt, it withholds writes that depend on that ID and continues independent authorized work.

When resuming work, the response model identifies the conversation passages that could affect its next action or its use of a prior result. Within those passages it [retrieves each input it lacks in full](references/ledger-schema.md#routing-input-and-selective-lookup). A summary or an earlier answer cannot substitute for the original wording.

The response model records its interpretation for the chosen input ID. It writes the objective in `current_goal`, the constraints in `constraints` and `non_goals`, and each criterion in `acceptance_criteria` with the source label defined under [Source rules](../boundary-contract/SKILL.md#source-rules).

The response model records each acceptance criterion with its own `id` and the owning work unit's `work_unit_id` and `contract_revision`. For a new work unit, the response model chooses a stable `work_unit_id` and sets `contract_revision` to 1. If the response model omitted the owner fields for a new criterion, it records the criterion with both fields before registering the response route. A response route cannot select an ownerless criterion.

When a selectable ownerless criterion matches the latest registered execution contract for this session, the response model follows [Guarded legacy ownership](references/ledger-schema.md#guarded-legacy-ownership). Resubmitting that criterion through `--delta-json` would create a separate row.

To add a criterion or change a criterion's definition after registration, the response model records all current criteria for that work unit with the same `work_unit_id` and the next `contract_revision` after the latest registered revision. To change only `selectable`, the response model keeps the criterion's `id`, `work_unit_id` and `contract_revision`.

The ledger stores a new acceptance criterion labeled `interpreted-as` with `selectable: false`, so a response route cannot select it. Report such an acceptance criterion as an assumption together with the result. When the human user approves it, update that acceptance criterion with `selectable: true`.

`routing_keywords` holds short terms for selecting work and `routing_summary` holds a concise current objective, the relevant constraints, the latest decision and who made it (the human user or the response model), and the next action. A write replaces only the fields it supplies. Neither field contains prompt text, tool output, full documents or repeated history. Send no update when nothing changed. `constraints`, `non_goals` and `open_questions` hold current values. Supply a field's complete current value only when it changes, and an empty list to remove all of its entries. Keep the human user's applicable restrictions when preparing a replacement.

The ledger also holds detailed work, authority and evidence records for the Core code that uses them. When the next decision needs one stored detail, read it by its JSON pointer:

```bash
session_intent_ledger.py --root "<ledger_root>" --platform "<platform>" --session-id "<session_id>" --read-state --pointer /latest_scope --expected-input-event-id "<input_event_id>"
```

When a decision depends on stored state, the response model checks the revision under [the lookup rules](references/ledger-schema.md#routing-input-and-selective-lookup). The returned top-level input ID identifies the latest receipt. A selected value can refer to a different input.

For a semantic update, the response model passes only the changes in `--delta-json` and names the input it is answering with `--expected-input-event-id`. Follow [the write procedure](references/ledger-schema.md#mutation-contract-and-recovery) to supply the revision and use the result for work selection. Do not create a second state file or an export only to read the current `interpreted-as` record. The canonical SQLite API, ownership, work contract and correction details are in [references/ledger-schema.md](references/ledger-schema.md); open the relevant section only for that operation.

## Input records and authority

[Canonical intake provenance](references/ledger-schema.md#canonical-intake-provenance) defines how Core code records input on each host; a notification never counts as human authority. A pending transcript lookup identifies no sender and grants no authority. The session that the host reports must match the session selected for a write. Core code reads and validates the ledger state for response route registration, context dispositions, execution that depends on authority, and completion records; supplied prose cannot replace those checks. A read-only lookup of an earlier session does not grant that session's permission to execute.

The response model can record a material correction of its conduct as one compressed `conduct_feedback` entry with a stable ID and a supported source. The response model assigns `user-said` when the human user asserted the correction and `interpreted-as` when the response model directly observed the mismatch. Core code validates the source label, not the sender or the observation's meaning. When the response model proposes a new correction to its conduct, it describes the conduct to change and the target of that correction, then asks the human user for confirmation. The response model does not ask again when recording a correction the human user has already stated. Confirmation of a model-proposed correction does not change the source of the model's observation. A constraint for future work is not evidence of an earlier failure. Task-router uses the current `interpreted-as` record; skill-evolution reads `conduct_feedback` only for its reports.

## Failure modes

Do not accumulate routing keywords, obsolete summaries or resolved questions. A successful ledger write does not establish that the work is complete. If Core rejects an input ID, check which receipt identifies the request. If it rejects a stale revision, follow [the write procedure](references/ledger-schema.md#mutation-contract-and-recovery). When storage fails, identify the missing record and withhold only work that depends on it.

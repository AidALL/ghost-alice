# Tool Output Semantics

[🇺🇸 English](./tool-output-semantics.md) | [🇰🇷 한국어](../ko/policies/tool-output-semantics.md)

Tool results distinguish an observation, an authenticated review, and an executed action. Human labels help readers; the documented machine fields govern consumers. Compatibility labels do not replace those fields.

## Host and hook responsibilities

The host validates tool arguments and enforces its permission rules, the role that [Responsibilities and flow](../../architecture.md#responsibilities-and-flow) assigns to it. The response model uses a reported argument error to correct the call it sends within what the human user's instructions authorize. Governance hooks read the records that Core code stores in the intent ledger (the fingerprint of the input the host delivered, the acceptance criteria with their source labels, and the response route) and the evidence. Those records do not by themselves establish the human user's grant; governance hooks do not infer tool capabilities from serialized text.

Hook status distinguishes a matching installation, configuration drift, disabled hooks and missing components. Drift requires examining the affected installed binding; it does not mean that every hook is absent. The [platform compatibility contract](installer-platform-compatibility-matrix.md) owns installation decisions.

Counts retain their declared unit. A unique finding count differs from physical occurrences, and an absent count is unknown.

## Review, output and continuation

[Evidence and native delivery](../../architecture.md#evidence-and-native-delivery) separates the response model's checks from a requested review of the actual reply. Core returns the review status and references to the reviewer. A `reviewed` receipt means the reviewer supported the individual claims and the complete reply. An `unsupported` receipt means at least one judgment lacked support. The [review procedure](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/references/response-review.md) covers missing evidence and recording failures.

```mermaid
flowchart TD
  M["Response model checks claims and the whole answer"] -->|One answer| H["Host displays the answer"]
  H -->|Stop event| S["Stop handler checks the route and report format"]
  S -->|observation_id, text and confirmed references| L["Ledger stores each observed reply"]
  R["Authorized reviewer"] -->|reply_key| L
  L -->|Reply, original selection and reviews for that key| R
  R -->|Judgments on claims and reply| C["Core authenticates and records the review"]
  C -->|Status and references| R
```

A review can support an accurate report of a failed test. The failure still leaves the corresponding criterion unresolved.

[Hook calls](../../architecture.md#hook-calls) describes native Stop. A notice reports route or format problems, unresolved criteria and declared follow-up. The reviewer looks up judgments by `reply_key`. A Stop observation alone cannot establish that the host displayed the answer. See the [session gate owner map](session-gate-matrix.md) for responsibilities.

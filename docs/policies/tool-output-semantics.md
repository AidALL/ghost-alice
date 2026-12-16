# Tool Output Semantics

[🇺🇸 English](./tool-output-semantics.md) | [🇰🇷 한국어](../ko/policies/tool-output-semantics.md)

[Documentation](../README.md)

Tool results distinguish an observation, an authenticated review, and an executed action. Human labels help readers; the documented machine fields govern consumers. Compatibility labels do not replace those fields.

## Host and hook responsibilities

The host validates tool arguments and enforces its permission rules, the role that [Responsibilities and flow](../../architecture.md#responsibilities-and-flow) assigns to it. The response model uses a reported argument error to correct the call it sends within what the human user's instructions authorize. Governance hooks read the records that Core code stores in the intent ledger (the fingerprint of the input the host delivered, the acceptance criteria with their source labels, and the response route) and the evidence. Those records do not by themselves establish the human user's grant; governance hooks do not infer tool capabilities from serialized text.

Hook status distinguishes a matching installation, configuration drift, disabled hooks and missing components. Drift requires examining the affected installed binding; it does not mean that every hook is absent. The [platform compatibility contract](installer-platform-compatibility-matrix.md) owns installation decisions.

Counts retain their declared unit. A unique finding count differs from physical occurrences, and an absent count is unknown.

## Review, output and continuation

An authorized reviewer identifies the [stored reply](../reference/reply-review.md) by `reply_key`. Core returns the status of one review when recording it. On lookup, Core combines the judgments recorded for that key.

| Status | What the recorded judgments establish |
| --- | --- |
| `unreviewed` | No judgment is recorded. |
| `conflict` | Reviewers both supported and rejected the same claim or the same whole reply. |
| `unsupported` | At least one judgment rejects a claim or the reply, with no conflict. |
| `unavailable` | A reviewer could not decide at least one item and there is no conflict or rejection. |
| `reviewed` | The reviewer supported the claims and the whole reply. |

```mermaid
flowchart TD
  M["Response model"] -->|Submits one answer| H["Host displays the answer"]
  H -->|Text supplied at Stop| S["Core checks the input link and report format"]
  S -->|Stores text and confirmed links| L["Ledger"]
  R["Authorized reviewer"] -->|Requests a reply by reply_key| C["Core review API"]
  C -->|Requests the reply, original selection and judgments| L
  L -->|Records for that key| C
  C -->|Returns review material and status| R
  R -->|Submits claim and whole-reply judgments| C
  C -->|Checks links and source references, then stores judgments| L
```

A review can support an accurate report of a failed test. The failure still leaves the corresponding criterion unresolved.

[Hook calls](../../architecture.md#hook-calls) describes native Stop. A notice reports route or format problems, unresolved criteria and declared follow-up. The reviewer looks up judgments by `reply_key`. A Stop observation alone cannot establish that the host displayed the answer. See the [session gate owner map](session-gate-matrix.md) for responsibilities.

# Reply delivery and review

[🇺🇸 English](./reply-review.md) | [🇰🇷 한국어](../ko/reference/reply-review.md)

[Documentation](../README.md) · [Architecture](../../architecture.md#evidence-and-native-delivery) · [Session rules](../policies/session-gate-matrix.md) · [Review status](../policies/tool-output-semantics.md)

The response model submits its final answer to the host once. The host displays the answer. When the host includes the answer in a Stop event, Core receives that same text. An authorized reviewer can retrieve the stored reply by key when a review is required.

## Which input does Core link to the reply?

The diagram shows a response model that names the input it is answering and registers its work selection. It assumes the host supplies the session ID and answer text and Core can write to the ledger.

~~~mermaid
sequenceDiagram
    participant M as Response model
    participant H as Host
    participant U as User
    participant C as Core
    participant L as Ledger
    M->>C: Name the input and register selected work
    C->>L: Record the selection and follow-up decision for that input
    M->>H: Submit the final answer once
    H->>U: Display the answer
    H->>C: Send Stop with the text and turn ID if available
    C->>L: Look up the named input and work selection
    L-->>C: Return turn information and registration details
    C->>C: Check the input and selection separately
    alt Core confirms the input
        C->>L: Store text and input under a new key with any valid selection
    else Core cannot confirm the input
        C->>L: Store only the text under a new reply key
    end
    C-->>H: Forward a separate notice only if needed and permitted
~~~

- **Input.** The turn IDs on Stop and the named input must match. If neither has a turn ID, the named input must be the latest intake. If the model names no input or Core cannot confirm it, Core stores only the text. It never looks for a substitute input.
- **Work selection.** Core links the registration sequence and interpretation at delivery to the reply only when the selection is current for that input. The Stop handler reports only follow-up work declared in that registration.
- **Reply record.** Core stores the reply under the session the host identifies. If the host omits the text, Core never looks for it in a transcript. Core assigns a separate `reply_key` to each reply it receives through Stop, even when the wording is identical.

The Stop handler reports issues such as a malformed completion block, unresolved criteria and declared follow-up work. The hook runner forwards the notice to the host when display is permitted. The notice neither changes the answer nor requests a rewrite. Silence does not establish that the answer is correct.

The [Stop handler](https://github.com/AidALL/ghost-alice/blob/main/_shared/stop_notice.py) calls [`assess_stop`](https://github.com/AidALL/ghost-alice/blob/main/_shared/native_completion.py) to check the input and report format. Its `build_stop_notice` function asks [`record_reply_text`](https://github.com/AidALL/ghost-alice/blob/main/session-intent-analyzer/scripts/session_intent_ledger.py) to store the reply.

## How does the reviewer select and judge a reply?

When the user or project requires a review after delivery, an authorized reviewer specifies the requested reply's `reply_key`. If the reviewer lacks the key, it requests the keys linked to the input. Unlinked replies do not appear in that list. The reviewer never substitutes another reply with the same wording.

~~~mermaid
sequenceDiagram
    participant R as Reviewer
    participant C as Core
    participant L as Ledger
    R->>C: Request the reply by key and specify whether to include text
    C->>L: Read the original interpretation, selection, judgments and requested text
    L-->>C: Return records for that key
    C-->>R: Return the records and the combined review status
    Note over R,C: A request for existing judgments ends here
    R->>C: Identify claims and original sources for a new review
    alt Core cannot verify the original selection
        C-->>R: Decline review preparation
    else Core confirms the link to the original selection
        C->>L: Link the claims and sources to the reply key
        C-->>R: Return the candidate reference
        R->>R: Check each claim and judge the whole reply
        R->>C: Submit the reference, claim judgments and overall judgment
        C->>C: Check reply, selection and source references
        C->>L: Record judgments under this reply key
        C-->>R: Return the reference and status for this review
    end
~~~

**Reading a reply and preparing a review are separate operations.** A reviewer that already holds the exact full reply can use `--without-text` to omit only the body from the lookup. A reviewer with the key can read a text-only record, but Core rejects a new review if it cannot verify the original work selection.

For a new review, the reviewer identifies claims by character ranges in prose or by the criteria named in a completion block. It checks each claim against the original evidence and judges the whole reply against the goal, constraints and acceptance criteria at delivery. It fetches missing input text only when it needs to check the model's interpretation against the user's instructions.

Before recording new support, Core checks the cited files' byte lengths and digests against the references recorded during preparation. The reviewer decides whether the evidence supports the claims. Later file deletion leaves recorded judgments intact. On lookup, Core returns `conflict` as the combined status if the recorded judgments both support and reject the same claim or the same reply as a whole. Judgments never carry over to a different reply key.

The [review code](https://github.com/AidALL/ghost-alice/blob/main/_shared/completion_assessment.py) separates lookup (`read_reply`), preparation (`prepare_reply_review`) and recording (`record_response_review`). See the [response review procedure](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/references/response-review.md#prepare-and-record-the-response-review) for permissions and commands.

### Ghost-ALICE for Antigravity

Apply this block only when the actual host is Antigravity. Paths are relative to the project root.

- Before the first task, read `.agents/ghost-alice/common-governance.md`. Open a needed skill at `.agents/skills/<name>/SKILL.md` if discovery is unavailable.
- With input recording enabled, use the session receipt and `.agents/skills/session-intent-analyzer/scripts/session_intent_ledger.py` under the shared contract. Confirm the current input against the ledger before recording its interpretation. If the input is absent or mismatched, leave it unwritten.
- Passive event samples cannot identify a user input. A model invocation can repeat within one input. Stop signals the end of an execution loop, even when background work remains.

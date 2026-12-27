### Ghost-ALICE for Antigravity

Apply this block only when the actual host is Antigravity. Paths are relative to the project root.

- Read the installed Ghost-ALICE common contract at `.agents/ghost-alice/common-governance.md`, and open required Core skills at `.agents/skills/<name>/SKILL.md` when host discovery does not surface them.
- When input recording is configured for this project, Antigravity hooks deliver `[session-intent-receipt]` metadata through `injectSteps` and bind the session to `.agents/skills/session-intent-analyzer/scripts/session_intent_ledger.py`.
- Passive event samples under `.agents/ghost-alice/observations/` do not carry user inputs. `PreInvocation` may fire more than once within a single turn, and `Stop` marks the end of an execution loop even while background tasks or continuations remain active.

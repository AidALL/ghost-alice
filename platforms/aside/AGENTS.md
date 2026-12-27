### Ghost-ALICE for Aside

Apply this block only when the actual host is Aside. Paths are relative to the project root.

- Read `.agents/ghost-alice/common-governance.md` before actionable work; it owns the shared contract.
- This project installs instructions, skills, and a local Aside reader; these instructions never start a watcher.
- When the operator supplies an exact current task ID and canonical numeric profile for recording, request the open input receipt via `python -I -B -X utf8 .agents/ghost-alice/aside_sync.py --profile PROFILE --session-id TASK_ID --receipt` and use only the returned coordinates for this turn.
- If the operator provides a one-turn exchange folder, read its `receipt.json`, verify the task ID, write `selection.json` with the six required strings (`input_event_id` copied from the receipt, `current_goal`, `work_unit_id`, `criterion`, `boundary_ref`, `reason`), and verify `result.json` reports the same input and `ready`.
- If a required skill is not auto-discovered, read `.agents/skills/<name>/SKILL.md` directly.
- Limit these host instructions to this project; they make no claims about the Aside account or general chats.

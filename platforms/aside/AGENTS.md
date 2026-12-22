### Ghost-ALICE for Aside

Apply this block only when the actual host is Aside. Paths are relative to the project root.

- Before the first task, read `.agents/ghost-alice/common-governance.md`, the shared contract.
- This project supplies instructions, skills and a local reader. The operator can select a single task or enable observation of new tasks in this project. These instructions do not start a watcher.
- When the operator supplies the exact current task ID and numeric profile for recording, request the open input receipt via `python -B .agents/ghost-alice/aside_sync.py --profile PROFILE --session-id TASK_ID --receipt`. Use only the returned coordinates for this turn. If the task or receipt is unavailable, leave the binding unresolved. Never select a task by recency.
- If the operator instead provides a one-turn exchange folder, read its `receipt.json` and verify the task ID. Use this mode only for a single normal execution unit with one user-supplied criterion and no remaining items. Write `selection.json` with exactly six strings (`input_event_id` copied from the receipt, `current_goal`, `work_unit_id`, `criterion`, `boundary_ref`, `reason`). Confirm the same input and `ready` in `result.json` before claiming registration. Never search for exchange folders.
- If a needed skill is missing from automatic discovery, read `.agents/skills/<name>/SKILL.md` directly.
- Without an actual receipt from this session, do not infer that a record was saved, a hook ran or approval was granted.
- Limit these instructions to this project. They make no claims about the Aside account or general chats.

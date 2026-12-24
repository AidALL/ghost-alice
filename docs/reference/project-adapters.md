# Aside and Antigravity for all projects

[한국어](../ko/reference/project-adapters.md) · [Installation guide](../getting-started/installation.md)

Run the standard installer once. On Windows, open `install.cmd`. On macOS or Linux, run `bash install.sh`. It detects existing user profiles and installs the shared contract and Core skills in `~/.ghost-alice/adapters/`. New and existing projects need no setup. The installer leaves project folders and application binaries alone.

## What runs automatically

- **Aside** gets a managed block in each numeric profile’s `~/.aside/u/N/AGENTS.md` and a skill under `skills/ghost-alice/`. A local reader starts now and at sign-in. It reads `state.db` in read-only mode and saves eligible new task inputs and final text replies in the local Core ledger. Tasks already present when the reader starts are excluded. This includes ordinary new tasks across projects and standalone tasks. Private, temporary, detached, branched and automated tasks are excluded.
- **Antigravity** gets a rule, a skill and three user hooks under `~/.gemini/config/`. The hooks verify conversation identity and transcript evidence. A project hook and a user hook reporting the same turn share a record. The installer leaves other hooks and trust settings alone.

## After an app update

The Aside reader closes the database after each poll and retries a lock or replacement. An app update can still reset user settings or change the database schema. Run the standard installer again to restore missing files. It preserves other instructions and refuses to overwrite edited managed content. The installer’s `--doctor` checks files and schema. An incompatible schema needs a reader update. File checks alone cannot establish that an app loaded its instructions.

Full removal stops the managed reader and removes its sign-in item, user hooks and managed files. It retains the ledger and any earlier project installations.

## Optional setup for a single project

The following sections describe the separate project installer and its recording options. You can skip them after a standard install.

Use Git and Python 3.11 or later. Run these commands in the Ghost-ALICE Git checkout that contains this script. Replace `path/to/project` with the existing project folder you open in the app. To select just one app, include only its name.

~~~sh
python -B scripts/project_adapters.py install aside antigravity --project "path/to/project"
python -B scripts/project_adapters.py doctor aside antigravity --project "path/to/project"
~~~

The installer adds a managed block for the selected hosts to the project’s `AGENTS.md` and copies the common contract to `.agents/ghost-alice/common-governance.md`. Both hosts share Core skills and support code under `.agents/skills/`. The command leaves global installations and running apps alone. Other tools that read project skills may discover them too.

## Check the host

- In an [Aside Project](https://docs.aside.com/help/how-aside-works), open the project folder. In a new task, ask for the common contract path and the first heading in `task-router`. Compare the answer with the files. The instructions direct Aside to read `.agents/skills/<name>/SKILL.md` when discovery misses a skill. Coverage is limited to that project.
- In [Antigravity](https://antigravity.google/docs/customization-discovery/), open the same folder as the workspace root and try a new conversation. Restricted Mode may block workspace hooks. The installer leaves trust settings unchanged.

`doctor` compares the installed files with the source and lists any event samples on disk. Verify the app separately in a fresh conversation.

## Aside inputs and replies

From the installed project folder, list eligible tasks for the local profile number under `~/.aside/u/`. Replace `0` with that number and `TASK_ID` with the exact ID from the list. The second command copies the selected task’s completed text requests and replies into the configured Core ledger. Add `--watch` to follow one task until Ctrl+C. Installation alone starts no recording.

~~~sh
python -B .agents/ghost-alice/aside_sync.py --profile 0 --list
python -B .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID
~~~

The first command below follows new eligible project tasks for ten minutes. It checks the local database every half second and excludes tasks present at startup. Reusing a deleted database row number can cause a new task to be missed. The second command returns a receipt only for one unambiguous open input of the named task. The watcher records that input before the final text arrives when the host exposes it. An aborted input can remain without a reply.

~~~sh
python -B .agents/ghost-alice/aside_sync.py --profile 0 --watch-project --watch-seconds 600
python -B .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID --receipt
python -B .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID --watch --watch-seconds 180 --exchange
~~~

The third command is an optional file exchange for a trusted project where the model has file tools. Give the selected task its exact ID and the fresh directory printed by the process. The model reads `receipt.json`, checks the ID and supplies six strings in `selection.json` as specified in the project instructions. This selects one normal execution unit with one user criterion, a boundary contract, and no remaining items. Core checks the input ID and revision and registers the interpretation and route together. The model checks `result.json` for the same ID and `ready`. A project writer could supply that selection. Use only with trusted writers and keep the directory private. Files remain in the project. The exchange ends on turn closure or timeout.

The reader opens the local Aside `state.db` in read-only mode. It checks the project folder and task working directory. It accepts unbranched user tasks from the Tasks page with one user message and one final text response per turn. It excludes private, temporary and detached tasks. Aborted, resumed, steered, incomplete or unsupported turns count toward `skipped`. Schema changes may require an adapter update. Replaying a turn keeps its original keys. A conflicting ID rolls back the batch.

Invalid UTF-8 or duplicate JSON keys cause the reader to skip the affected turn. Core keeps the original task ID and stores the local profile number as `source_profile`. If a previous import of that task ID has a different or unknown profile, the reader stops before appending any turns. Use separate ledger folders for colliding task IDs.

The user role describes how Aside received the prompt. It cannot distinguish a person from another app pasting text. An observed pair has status `host-turn`. A matching model declaration yields `explicit`. Neither grants human approval. To inspect it, run `.agents/skills/_shared/completion_assessment.py trace-replies` with `GHOST_ALICE_PLATFORM=aside`, the exact task ID in `GHOST_ALICE_SESSION_ID` and the absolute ledger folder in `GHOST_ALICE_SESSION_INTENT_ROOT`. Removing the project adapter keeps the ledger.

## Antigravity inputs and replies

Recording starts off. The first command enables it and the second disables it. Omit the flag to retain the existing setting. This option is independent of event observation.

~~~sh
python -B scripts/project_adapters.py install antigravity --intent --project "path/to/project"
python -B scripts/project_adapters.py install antigravity --no-intent --project "path/to/project"
~~~

The [Antigravity hooks](https://antigravity.google/docs/hooks/) send the session ID and workspace to the project adapter. At session start, the adapter asks Core for the session receipt. Before a model call, it compares the prompt with the last completed explicit user step in the conversation's local transcript. Core stores the exact matching prompt in its configured intent ledger. Repeated calls for a single step create one input. Sending the same text in another step creates another input. Missing, truncated or mismatched evidence leaves the input unwritten. Check the receipt and the latest input in the ledger before recording an interpretation. Disabling or removing the adapter preserves the ledger.

At a normal idle Stop the adapter records the terminal model text. A later explicit input can recover an earlier terminal response from the transcript. This recovery cannot prove the earlier Stop reason. Intermediate tool calls, incomplete records and mismatched prompts supply no reply evidence.

For each invocation the adapter reads only the file named by `transcriptPath` in the current conversation’s log directory. Both `transcript.jsonl` and `transcript_full.jsonl` are supported. If the named file is incomplete, the adapter never substitutes the other file. The full transcript can preserve long requests that the shorter log truncates.

## Optional Antigravity observation

Observation starts off. The first command enables it and the second disables it. Omit the flag to keep the existing setting.

~~~sh
python -B scripts/project_adapters.py install antigravity --observe --project "path/to/project"
python -B scripts/project_adapters.py install antigravity --no-observe --project "path/to/project"
~~~

Enabling observation adds a `ghost-alice` entry to `.agents/hooks.json`. The command uses absolute paths to the local Python interpreter and the project. Run the install command again after moving either. Review local paths and observations before sharing project files.

[Antigravity hooks](https://antigravity.google/docs/hooks/) report session start, events before and after model invocations and tool calls, and execution loop termination. The observer keeps one latest sample per event in `.agents/ghost-alice/observations/`. It retains only the event name, invocation number when supplied, recognized stop reason and idle flag. It discards prompts, replies, error text and conversation IDs.

Several invocations may belong to a single input. A `Stop` event signals the end of an execution loop even without a reply or conversation ID. Missing or unexpected reasons map to `UNKNOWN`. With `fullyIdle: false`, background work may remain. The observer never blocks execution or requests continuation.

## Update and remove

Run `install` again to refresh changed source files. The installer reports edited managed files or collisions with another owner before writing. Preserve your changes and compare them with the original installation. If a newer checkout no longer includes a managed path, uninstall with the previous checkout before installing the new version.

~~~sh
python -B scripts/project_adapters.py uninstall aside --project "path/to/project"
python -B scripts/project_adapters.py uninstall antigravity --project "path/to/project"
~~~

Removing one host keeps the files shared with the remaining host. Removing the last one cleans up the managed block and owned files. Other project instructions and hook entries remain in place.

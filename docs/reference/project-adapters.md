# Aside and Antigravity for all projects

[🇺🇸 English](./project-adapters.md) | [🇰🇷 한국어](../ko/reference/project-adapters.md)

[Installation guide](../getting-started/installation.md)

The [standard installation](../getting-started/installation.md#quick-install) detects Antigravity and Aside alongside Claude Code and Codex. It installs their shared instructions and Core skills in `~/.ghost-alice/adapters/` and tracks managed files in `manifest.json`. Existing and new projects need no separate setup. Project folders and app binaries stay untouched.

Open each app once before installation. The installer detects Antigravity when it finds `~/.gemini/antigravity/`, `~/.gemini/antigravity-ide/` or `~/.gemini/antigravity-cli/`. The shared `~/.gemini/config/` folder alone does not identify an Antigravity installation. For Aside, the installer looks for numeric profile folders under `~/.aside/u/`.

## What runs automatically

- **Aside** installs a managed block in `~/.aside/u/N/AGENTS.md` and a skill under `skills/ghost-alice/` for each canonical numeric profile (`0` or ASCII digits without a leading zero). It uses `~/Library/LaunchAgents/org.ghost-alice.aside.N.plist` and a named `Ghost-ALICE Aside N` launcher on macOS, `$XDG_CONFIG_HOME/autostart/ghost-alice-aside-N.desktop` (default `~/.config/autostart`) on Linux, and a visible `Ghost-ALICE Aside N.cmd` console in the Windows Startup known folder. The watcher runs Python with `-I -B -X utf8` and reads the profile's `state.db` in read-only mode. It leaves Browser `User Data` alone. A managed reader checks its account home, including `~/.aside/runtime/home`, and the installation's registered ledger before writing. During a managed restart, `AsideWatcherParticipant` checks the reader's PID, lifetime token, ledger path and migration generation before enabling writes.
- **Antigravity** receives the global plugin under `~/.gemini/config/plugins/ghost-alice/` containing `plugin.json`, native root `hooks.json` (`SessionStart`, `PreInvocation`, and `Stop` executing verified Python directly with `-I -B -X utf8`), `rules/ghost-alice.md` (`trigger: always_on`), and `skills/ghost-alice/SKILL.md`, alongside legacy `~/.gemini/config/` compatibility files. Pure-Python 6-stage validation (`files_present`, `structure_valid`, `config_registered`, `user_enabled`, `surface_loaded`, `hook_executed`) inspects `~/.gemini/config/config.json` strictly read-only without mutating user enablement and runs `agy plugin validate` only as an optional auxiliary check when `agy` is installed. The hooks validate `conversationId` as a canonical UUID host-scoped candidate (without polluting shared `session_identity.PAYLOAD_KEYS`), verify pre-write binding conflicts, and deduplicate turns even when both global and project hooks fire. The installer leaves `~/.gemini/config/config.json`, other plugins, other hooks, and trust settings alone.

## After an app update

The Aside reader closes the database after each poll and retries a lock or replacement without advancing its cursor on transient SQLite locks or validation mismatches (`ValueError`). An app update can still reset user settings or change the database schema. Run `ghost-alice update` or the standard installer again to restore missing files. It preserves other instructions and refuses to overwrite edited managed content. The installer's `--doctor` runs the pure-Python 6-stage Antigravity plugin validator, checks Aside files and schema, and reports the five independent states (`installed`, `configured`, `runtime_started`, `host_adopted`, `recording_verified`). An incompatible schema needs a reader update. File checks alone cannot establish that an app loaded its instructions.

Full removal stops verified managed Aside watchers and removes unchanged login items under the current OS-approved roots. If a former login root no longer qualifies, the installer preserves the old item and warns you. Removal cleans managed adapter files, including the Antigravity plugin and managed legacy files. It leaves `~/.gemini/config/config.json`, the ledger and separately installed projects in place.

## Optional setup for a single project

Use this setup only when you want to connect a particular folder. If you installed the apps for your whole account, skip to the recording rules below.

Use Python 3.11 or later. A checkout uses Git to enumerate files. The installed Core package uses its verified file catalog and works without Git. Replace `path/to/project` with the existing project folder you open in the app. To select just one host, include only its name. The primary entrypoint is `ghost-alice project` (from any directory once Core is installed); `scripts/project_adapters.py` inside a Ghost-ALICE checkout remains a thin compatibility wrapper delegating to `_shared/installer/adapter_install.py`.

~~~sh
~/.ghost-alice/bin/ghost-alice project install aside antigravity --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project status aside antigravity --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project doctor aside antigravity --project "path/to/project"
~~~

Supported project actions are `install`, `status`, `doctor`, `update`, `repair`, and `uninstall`. On Windows, invoke `"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" project <action> HOST [HOST ...] --project "C:\path\to\project"`. From a repository checkout, `python -I -B -X utf8 scripts/project_adapters.py <action> aside antigravity --project "path/to/project"` runs the same shared implementation.

The installer adds a managed block for the selected hosts to the project's `AGENTS.md` and copies the common contract to `.agents/ghost-alice/common-governance.md`. Both hosts share Core skills and support code under `.agents/skills/`. Project hooks emit direct verified Python `-I -B -X utf8` commands without `/bin/sh -c` wrappers. The command leaves global installations and running apps alone. Other tools that read project skills may discover them too.

## Check the host

- In an [Aside Project](https://docs.aside.com/help/how-aside-works), open the project folder. In a new task, ask for the common contract path and the first heading in `task-router`. Compare the answer with the files. The instructions direct Aside to read `.agents/skills/<name>/SKILL.md` when discovery misses a skill. Coverage is limited to that project.
- In [Antigravity](https://antigravity.google/docs/customization-discovery/), open the same folder as the workspace root and try a new conversation. Restricted Mode may block workspace hooks. The installer leaves trust settings unchanged.

`doctor` compares the installed files with the source and lists any event samples on disk. Verify the app separately in a fresh conversation.

## Aside inputs and replies

From the installed project folder, list eligible tasks for the local profile number under `~/.aside/u/`. Replace `0` with that number and `TASK_ID` with the exact ID from the list. The second command copies the selected task’s completed text requests and replies into the configured Core ledger. Add `--watch` to follow one task until Ctrl+C. Installation alone starts no recording.

~~~sh
python -I -B -X utf8 .agents/ghost-alice/aside_sync.py --profile 0 --list
python -I -B -X utf8 .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID
~~~

The first command below follows new eligible project tasks for ten minutes. It polls every half second and excludes tasks already present at startup. Reusing a deleted row number can hide a new task. A lock, migration barrier or failed recording leaves the affected cursor unchanged for retry. The second command returns a receipt for one unambiguous open input. An aborted input can remain without a reply.

The global profile watcher resumes a `tasks-page` session after restart only when a prior `profile-watch` input belongs to the current consent period. The watcher checks a digest of the registration token before resuming a task or completing an automatically staged turn. A new registration after withdrawal cannot resume the previous registration’s tasks or collect intervening turns. A one-time import or receipt grants no continuing coverage. For a pre-existing task with only an open receipt, or a `new-tab` task, the watcher can finish just the matching staged turn. Private, temporary, detached, branched and automated tasks stay excluded. The watcher does not resume legacy `tasks-page` inputs without explicit evidence of consent. Users can reselect an unfinished input with `--receipt` or explicitly import a task with `--session-id`.

~~~sh
python -I -B -X utf8 .agents/ghost-alice/aside_sync.py --profile 0 --watch-project --watch-seconds 600
python -I -B -X utf8 .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID --receipt
python -I -B -X utf8 .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID --watch --watch-seconds 180 --exchange
~~~

The third command is an optional file exchange for a trusted project where the model has file tools. Give the selected task its exact ID and the fresh directory printed by the process. The model reads `receipt.json`, checks the ID and supplies six strings in `selection.json` as specified in the project instructions. This selects one normal execution unit with one user criterion, a boundary contract, and no remaining items. Core checks the input ID and revision and registers the interpretation and route together. The model checks `result.json` for the same ID and `ready`. A project writer could supply that selection. Use only with trusted writers and keep the directory private. Files remain in the project. The exchange ends on turn closure or timeout.

The reader opens the local Aside `state.db` in read-only mode. It checks the project folder and task working directory. It accepts unbranched user tasks from the Tasks page with one user message and one final text response per turn. It excludes private, temporary and detached tasks. Aborted, resumed, steered, incomplete or unsupported turns count toward `skipped`. Schema changes may require an adapter update. Replaying a turn keeps its original keys. A conflicting ID rolls back the batch.

Core stores the task ID and `source_profile`. Invalid UTF-8 or duplicate JSON keys cause the reader to skip a turn. A conflicting or unknown profile blocks further turns. For an older `new-tab` reply missing its profile, Core requires the exact profile, turn and trigger in the input key, the linked input event and the matching prompt digest. Use separate ledger folders for colliding task IDs.

The user role describes how Aside received the prompt. It cannot distinguish a person from another app pasting text. An observed pair has status `host-turn`. A matching model declaration yields `explicit`. Neither grants human approval. To inspect it, run `.agents/skills/_shared/completion_assessment.py trace-replies` with `GHOST_ALICE_PLATFORM=aside`, the exact task ID in `GHOST_ALICE_SESSION_ID` and the absolute ledger folder in `GHOST_ALICE_SESSION_INTENT_ROOT`. Removing the project adapter keeps the ledger.

## Antigravity inputs and replies

Recording starts off. The first command enables it and the second disables it. Omit the flag to retain the existing setting. This option is independent of event observation.

~~~sh
~/.ghost-alice/bin/ghost-alice project install antigravity --intent --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project install antigravity --no-intent --project "path/to/project"
~~~

[Antigravity hooks](https://antigravity.google/docs/hooks/) supply the session ID and workspace. At `SessionStart` the adapter requests a session receipt. At `PreInvocation` it checks the installation and ledger, workspace and designated transcript, then matches the exact prompt to the latest complete explicit user step. `GHOST_ALICE_TRANSCRIPT_WAIT_MS` allows up to 400 ms for a delayed file or row. A retry of the same step reuses the input ID and can recreate a missing `pending` record after interruption. The same text at a later step creates another input.

The project and global hooks serialize delivery in `session-checks.sqlite3`. The sender checks the pending key, input ID and digest under the write lock and commits `emitted` after stdout flushes. A failed flush leaves the receipt pending. A crash after output but before commit can cause another delivery. Only independent host evidence can establish receipt by the host. Check the receipt and latest input before recording an interpretation.

A `Stop` must match the latest observed input and carry `terminationReason=NO_TOOL_CALL`, `fullyIdle=true` and `continuationActive=false`. The designated transcript must contain a complete turn and end in a completed model response without tool calls. `USER_CANCELED` and `ERROR` mark the observed turn `CANCELED` or `FAILED`. A nonfinal Stop leaves the turn `UNRESOLVED` when the adapter can identify and persist it. An unchanged partial candidate cannot become final on retry. The adapter requires a later eligible Stop for that same turn with new complete evidence. An unreadable disposition store blocks finalization. A later input never recovers an earlier reply, even when the earlier Stop was lost.

For each invocation the adapter reads only the file named by `transcriptPath` in the current conversation's log directory. Both `transcript.jsonl` and `transcript_full.jsonl` are supported. If the named file is incomplete, the adapter never substitutes the other file. The full transcript can preserve long requests that the shorter log truncates.

## Optional Antigravity observation

Observation starts off. The first command enables it and the second disables it. Omit the flag to keep the existing setting.

~~~sh
~/.ghost-alice/bin/ghost-alice project install antigravity --observe --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project install antigravity --no-observe --project "path/to/project"
~~~

Enabling observation adds a `ghost-alice` entry to `.agents/hooks.json` using direct verified Python `-I -B -X utf8` commands with absolute paths to the local Python interpreter and the project. Run `project update` or `project install` again after moving either. Review local paths and observations before sharing project files.

[Antigravity hooks](https://antigravity.google/docs/hooks/) report session start, events before and after model invocations and tool calls, and execution loop termination. The observer keeps one latest sample per event in `.agents/ghost-alice/observations/`. It retains only the event name, invocation number when supplied, recognized stop reason and idle flag. It discards prompts, replies, error text and conversation IDs.

Several invocations may belong to a single input. A `Stop` event signals the end of an execution loop even without a reply or conversation ID. Missing or unexpected reasons map to `UNKNOWN`. With `fullyIdle: false`, background work may remain. The observer never blocks execution or requests continuation.

## Update and remove

Use `project update` or `project install` to refresh managed files and retire unchanged paths dropped from the selected host's payload. `project repair` restores missing managed files. The installer preserves edits and reports ownership conflicts. If a saved package is incomplete or a catalog digest differs, restore the package before retrying. A missing cataloged file does not authorize deleting the project copy.

~~~sh
~/.ghost-alice/bin/ghost-alice project update aside antigravity --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project repair aside antigravity --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project uninstall aside --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project uninstall antigravity --project "path/to/project"
~~~

Removing one host keeps the files shared with the remaining host. Removing the last one cleans up the managed block and owned files. Other project instructions and hook entries remain in place.

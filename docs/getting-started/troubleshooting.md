# Troubleshooting

[🇺🇸 English](./troubleshooting.md) | [🇰🇷 한국어](../ko/getting-started/troubleshooting.md)

[Documentation](../README.md)

This document is a fast recovery playbook for cases where a user cannot pull the latest repository docs while installing or updating Ghost-ALICE. The GitHub Wiki home links to this guide online, so users can read it without updating their checkout.

- Wiki: [GitHub Wiki home](https://github.com/AidALL/ghost-alice/wiki)
- Repo copy: `docs/getting-started/troubleshooting.md`

## Contents

- [Git Update Recovery](#git-update-recovery)
- [Target Symptoms](#target-symptoms)
- [1. Fix Identity Errors First](#1-fix-identity-errors-first)
- [2. Inspect Current State](#2-inspect-current-state)
- [3. When Local Changes Are Not Needed](#3-when-local-changes-are-not-needed)
- [4. When Local Changes Must Be Preserved](#4-when-local-changes-must-be-preserved)
- [5. Run the Installer After Git Is Clean](#5-run-the-installer-after-git-is-clean)
- [6. Operating Principles](#6-operating-principles)
- [Installation stopped after a skill backup](#installation-stopped-after-a-skill-backup)
- [Git Hook Registration Failure](#git-hook-registration-failure)
- [Native Hook Trust And Reload](#native-hook-trust-and-reload)
- [Runtime Binding Drift And Missing Interpreters](#runtime-binding-drift-and-missing-interpreters)
- [Antigravity Plugin Verification And Transcript Limits](#antigravity-plugin-verification-and-transcript-limits)
- [Aside Watcher, Login Roots, And Ledger Migration Barrier](#aside-watcher-login-roots-and-ledger-migration-barrier)
- [Input Records And Diagnostics](#input-records-and-diagnostics)

## Git Update Recovery

### Target Symptoms

These messages come from Git while updating the local checkout. To update only installed Core, run the [installed update command](./installation.md#update) from any directory. To update the checkout too, find the matching symptom below.

- `Committer identity unknown`
- `CONFLICT (content)`
- `CONFLICT (add/add)`
- `Automatic merge failed; fix conflicts and then commit the result.`
- `error: Your local changes to the following files would be overwritten by merge`
- `error: 다음 파일의 로컬 변경 사항을 병합 때문에 덮어 쓰게 됩니다` (the same error shown by a Korean-locale Git installation)
- `## main...origin/main [ahead N, behind M]`
- `git status --short` shows `UU` or `AA`

If the current branch can fast-forward to its upstream and you want to save local edits, run this command from the checkout.

```bash
cd ~/ghost-alice
bash install.sh --update-source
```

This command saves local tracked and untracked changes in the checkout in `git stash`, fast-forwards the checkout, and leaves the stash for the human user to review. If Git merges new commits in the registered install source, the [post-merge hook](./installation.md#install-source) can start an automatic installation.

On Windows, use `.\install.cmd --update-source` for the same installer path. If PowerShell shows `cannot be loaded because running scripts is disabled`, the wrapper invokes PowerShell with `-NoP -EP Bypass` (short for `-NoProfile -ExecutionPolicy Bypass`) and does not change the user or machine execution policy.

If raw `git pull` is already blocked before the checkout can receive `--update-source`, use the bootstrap one-command update:

```bash
cd ~/ghost-alice && git fetch origin main && git show FETCH_HEAD:scripts/bootstrap-source-update.sh | /bin/bash -s --
```

The bootstrap updater runs from the fetched remote blob independently of the local installer, saves source-local tracked and untracked changes in `git stash`, fast-forwards `~/ghost-alice`, and then runs the updated installer. For non-default checkout locations, set `GHOST_ALICE_SOURCE_DIR=/path/to/ghost-alice` before the command.

### 1. Fix Identity Errors First

`Committer identity unknown` means Git cannot create a merge commit because author identity is missing. Configure it once with the user's own account values.

```bash
git config --global user.email "you@example.com"
git config --global user.name "your-name"
```

If a conflict has already started, do not repeat `git pull` immediately after setting identity. Inspect the current state in step 2, then use step 3 or step 4 according to the human user's decision to discard or preserve the local changes in the checkout.

### 2. Inspect Current State

```bash
git status --short --branch
git diff --name-only --diff-filter=U
```

If `UU` or `AA` appears, the checkout is already in a merge conflict. The human user first decides whether to preserve or discard the local changes in the checkout.

### 3. When Local Changes Are Not Needed

Use this path only when the human user has decided that the local changes in the checkout can be discarded, such as for a deployment clone or an installer-only clone.

If `git status --short` already shows `UU` or `AA`, abort the merge first.

```bash
git merge --abort
```

Then refetch upstream and align the local checkout with the public `main`.

```bash
git fetch origin
git reset --hard origin/main
git clean -nd
git clean -fd
git pull --ff-only
```

Cautions:

- `git reset --hard origin/main` moves tracked-file content and the local commit position to `origin/main`.
- `git clean -nd` is a delete preview.
- `git clean -fd` actually deletes untracked files and directories. Do not run it if the preview lists anything the human user wants to keep.

### 4. When Local Changes Must Be Preserved

If local docs, skills, or scripts were edited, do not run a destructive reset first. Use the safe source update path or create a backup branch and save diffs.

Preferred path for a normal fast-forward update:

```bash
cd ~/ghost-alice
bash install.sh --update-source
git stash list
git stash show -p stash@{0}
```

If the local installer lacks the update option, use the bootstrap path in [Git Update Recovery](#git-update-recovery).

Only reapply the stash if the human user still wants the local changes that the installer's `--update-source` saved in it:

```bash
git stash pop stash@{0}
```

Manual backup path:

```bash
git status --short --branch
git branch backup/before-update-YYYYMMDD-HHMM
git diff > ghost-alice-local.diff
git diff --staged > ghost-alice-local-staged.diff
```

Then share `git status --short --branch`, the conflict file list, and both diff files with the maintainer. To resolve it directly, remove conflict markers, run tests, and commit the result.

### 5. Run the Installer After Git Is Clean

If Git stopped before your first installation finished, run `bash install.sh` or `.\install.cmd` from the recovered checkout as shown in [Quick Install](./installation.md#quick-install).

For an existing installation, use these commands to update all detected hosts (Claude Code, Codex, Antigravity, and Aside) together and check the result. For Option 2 project-scoped installations, run `ghost-alice project doctor HOST --project PATH`. The Windows example uses Command Prompt. For PowerShell, see [Update](./installation.md#update).

```bash
~/.ghost-alice/bin/ghost-alice update
~/.ghost-alice/bin/ghost-alice --doctor
~/.ghost-alice/bin/ghost-alice --status
```

```cmd
"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" update
"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" --doctor
"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" --status
```

If `Doctor` or `Status` reports a pending merge warning, the installer created a protective backup during install. Open a fresh Claude Code/Codex session and ask it to review backed-up changes. The response model follows merge-companion to explain the choices, and the human user decides what to keep.

### 6. Operating Principles

- If `git pull` creates a merge conflict, the installer cannot resolve that conflict for the user.
- A blocked-user guide is not enough when it exists only inside the repo. Keep an online source link available from the Wiki so the guide can be read without pulling.
- If `git status --short` still shows `UU` or `AA` in the checkout you are recovering, resolve those files before running that checkout’s install script.

## Installation stopped after a skill backup

If the installer stops while removing a discontinued skill such as `jailbreak-detector`, find `retired-incomplete` in the details log named on screen. Check the host, the original path (`path`), `reason` and any `errors`. The installer deletes unchanged managed skills in place. If it cannot update the installation records afterward, run the same command again to clear the remaining references. For a recorded move, keep the [recovery files](../reference/installer-architecture.md#retirement-and-final-cleanup) in place.

- If the log says only the holder of `install.lock` or its child can write the record, wait for the previous installer to exit. Leave the lock file, backup and `work.json` in place. To finish removing the discontinued skill, run an installer from [v0.6.2](https://github.com/AidALL/ghost-alice/releases/tag/v0.6.2) or later. With `--local-source`, check the version of the installer in the selected folder.
- If the installation has a registered source and each selected host still has a supported Core skill, follow [Update](./installation.md#update) to keep each host's selection. To repeat an automatic installation from a checkout, run `bash install.sh` or, in Windows PowerShell, `.\install.cmd` from that checkout. Without skill names these install the default Core set. Repeat any host or skill choices you made, omitting discontinued skills.
- If the installer reports `retirement-content-changed` or `retirement-path-collision`, keep both paths intact. Compare the original and backup paths in the log with the files on disk before retrying. The installer will stop again while the recorded contents differ or both paths exist.

## Git Hook Registration Failure

The installer stops with exit code 1 when it cannot write `core.hooksPath` to the shared configuration file of the install source's repository, or cannot write the files in `~/.ghost-alice/git-hooks`. It restores those files before it stops, so the install record, the installed files and the Git setting stay unchanged. The message shows Git's error, the configuration file and, when it exists, the `config.lock` beside that file.

1. If the message names a `config.lock`, confirm that no Git command is running in that repository, then delete only that file.
2. If the error is a permission error, make the named file or folder writable, or install with `--adopt-source` from a checkout that you can write.
3. Run the same installation command again.

## Native Hook Trust And Reload

Check the five independent states—`installed`, `configured`, `runtime_started`, `host_adopted`, and `recording_verified`—alongside hook trust separately. New Claude Code and Codex hooks execute verified Python directly with `-I -B -X utf8` and carry structured `ghost-alice-hook-invocation.v2` internal JSON payloads, while three-tier ownership classification (`verified_owned`, `recognized_legacy`, `candidate`, plus `unowned`) preserves non-owned hooks such as `iterm2/cc-status`. On Windows, Codex looks up each hook by its native path in `hooks.state`. If the stored path uses forward slashes (`/`), Codex can mark the hook as `untrusted` even when its hash matches. A `modified` state means the stored hash does not match the current hook.

1. Back up your local configuration and run the Core installer. It migrates old path keys and preserves disabled hooks and unrelated hook entries. When replacing a managed command, it updates `trusted_hash` only if the saved hash matched the previous command. If Codex still asks for trust after reload, review the command before accepting. If several obsolete registrations map to one replacement, it stays disabled. Review its command in Codex before enabling it.
2. Use the host's available reload controls. If the active host still uses an older command or trust entry, fully exit and reopen it; starting another conversation alone is not proof of reload.
3. Observe the next actual input and routing in that session. Installed files and a separate diagnostic process do not establish what the active host invoked.

Keep Ghost-ALICE hooks and audit records enabled. If a registration is missing, repeat step 1. Reuse completed business checks under the [evidence reuse rule](../../architecture.md#evidence-and-native-delivery).

## Runtime Binding Drift And Missing Interpreters

Static diagnostic commands (`--doctor`, `--status`, `--help`, and `--list`) never auto-install Python in `install.sh` or `install.ps1`. If Python 3.11+ is absent, install Python 3.11+ manually or run an installation command (`bash install.sh` or `.\install.cmd`) that prepares prerequisites. On Windows, `WindowsApps` reparse points are classified in five ways before execution so `Microsoft.DesktopAppInstaller` Store redirectors (`python.exe`/`python3.exe`) are rejected without launching Microsoft Store while working App Execution Aliases such as `pwsh.exe` remain usable.

When an installed Python or Node interpreter moves or becomes incompatible—for example after a Homebrew `Cellar` upgrade or a Windows `WindowsApps` package version update—`--doctor` reports `registered_missing`, `fallback_available`, `selected_provider`, and `selection_source` distinctly without rewriting configuration. Explicit `GHOST_ALICE_PYTHON` choices that go missing or fail capability checks are preserved distinctly in `--doctor` rather than silently overwritten. Remember that consumer capabilities are checked independently: Core, hooks, Aside, and Antigravity require Python 3.11+, whereas the optional macOS Context Gateway requires Python 3.14+ with working `compression.zstd`. Node resolution is also host-isolated: Codex `config.toml` (`NODE_REPL_NODE_PATH`) is never used as a fallback for Claude Code. Run `~/.ghost-alice/bin/ghost-alice update` (Windows: `"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" update`)—or `--repair` for Antigravity and Aside user adapters—after restoring a compatible runtime to rebind hooks and launchers transactionally.

## Antigravity Plugin Verification And Transcript Limits

For Antigravity's global 1A plugin (`~/.gemini/config/plugins/ghost-alice/`), `--doctor` runs a pure-Python 6-stage validator reporting `files_present`, `structure_valid`, `config_registered`, `user_enabled`, `surface_loaded`, and `hook_executed`, plus optional `agy` CLI validation when `agy` is installed. Ghost-ALICE inspects `~/.gemini/config/config.json` read-only and never modifies user plugin enablement; if `config_registered` is `unregistered` or `user_enabled` is `disabled`, enable the plugin directly in Antigravity rather than expecting the installer to edit `config.json`.

During a turn, `platforms/antigravity/intent.py` reads only the designated `transcriptPath` supplied by the hook and never substitutes a sibling transcript file. If a `PreInvocation` transcript flush lags, set `GHOST_ALICE_TRANSCRIPT_WAIT_MS` (bounded at 400 ms) only if needed. On `Stop`, turns ending with `USER_CANCELED` or `ERROR` record terminal `CANCELED` or `FAILED` markers so later invocations cannot mis-recover them, while truncated transcripts or active continuations (`continuationActive: true` without final idle completion) remain `UNRESOLVED` rather than finalizing partial text or blanket-canceling the turn.

## Aside Watcher, Login Roots, And Ledger Migration Barrier

Aside profile adapters validate numeric profiles with canonical `ProfileId` (`"0"` or nonzero-leading ASCII digits, rejecting `"00"` or `"01"`), validate virtual home ownership (`~/.aside/runtime/home`), and check environment binding conflicts before writing. If the watcher encounters a transient SQLite lock or a validation mismatch (`ValueError`), it leaves its profile cursor unchanged so locked turns retry safely and mismatches stay visible. On Windows, the Aside Startup item uses `SHGetKnownFolderPath(FOLDERID_Startup)` and preserves a visible console window; on Linux it follows `$XDG_CONFIG_HOME/autostart` (or `~/.config/autostart`), and on macOS it uses `~/Library/LaunchAgents`.

If a ledger write fails with `MigrationBarrierActive`, an active or interrupted ledger migration left `~/.ghost-alice/ledger-migration-barrier.json` in place (or the barrier file is unreadable/corrupt, which fails closed to protect ledger integrity). Do not delete the barrier file manually while a move may be incomplete; run the next locked command (`~/.ghost-alice/bin/ghost-alice update` or `--repair`) to recover uncommitted changes or resume post-commit participant readiness and clear the barrier safely. Similarly, if an interrupted cross-volume publish left a `.ghost-alice-install-rollback` directory beside a target, leave it in place for the next locked recovery run.

## Input Records And Diagnostics

The Claude Code and Codex input hooks record nonempty prompts on receipt. A Claude Code input ID remains valid while Core locates its transcript row. Identical text alone cannot identify that row.

From the installer folder run `bash install.sh --doctor` or, on Windows, `.\install.cmd --doctor`. The `native-intake-failures` list reports exceptions while linking Claude Code inputs to transcript rows, with the type, count and last occurrence per session. If the count keeps growing, redact sensitive details and share the affected diagnostic lines with the maintainer. Leave the ledger intact.

Doctor's `hook-failures` section reads hook logs across host folders for the last 14 days. It counts hook invocations with an intake failure recorded in the hook log instead of the ledger, a child launch failure, a Stop notice preparation failure or a file-write failure reported by a legacy hook. A row with several failure fields counts once. The section shows at most the five sessions with the most recent failures, with each session's count and latest failure details. It excludes intake summaries already recorded in the ledger and Stop notice judgments about the response model's work. Its count is separate from the ledger's `native-intake-failures` count.

Doctor's `intake-hook-degraded` section reads `ledger-degraded.json` under the selected platform's configured ledger root and lists the session, recorded reason and time. This marker reports an intake-hook processing error; the hook can write it after storing the input if session metadata generation fails, and can leave it behind if marker deletion fails. It is neither a complete failure history nor proof that the input was not stored. Doctor's temporary golden test checks current runtime behavior separately. Doctor reports unreadable logs or markers, leaves the original records unchanged and does not change `overall` or the exit code because of these lists.

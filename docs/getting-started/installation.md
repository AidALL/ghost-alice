# Installation And Update Guide

[🇺🇸 English](./installation.md) | [🇰🇷 한국어](../ko/getting-started/installation.md)

[Documentation](../README.md)

## Quick Install

Ghost-ALICE saves the text of the prompts and replies it receives from the app on your computer. These records remain after you [uninstall Ghost-ALICE](./uninstall.md).

Save your work. On Windows, open **PowerShell 7** from Start. The Windows installer runs without WSL or Git Bash. On Linux or macOS, open **Terminal**. Use the WSL instructions only when installing inside a Linux distribution.

Install [Git](https://git-scm.com/downloads) first. Windows also requires [PowerShell 7.6 or later](https://learn.microsoft.com/powershell/scripting/install/installing-powershell-on-windows).

Use the [copy button for your system](https://aidall.github.io/ghost-alice/#get-started) or copy a command below. Paste it and press Enter. The same command works for both installation and updates.

### Windows · PowerShell

```text
if (Test-Path "$HOME/.ghost-alice/bin/ghost-alice.cmd" -PathType Leaf) { & "$HOME/.ghost-alice/bin/ghost-alice.cmd" update } else { git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice"; if ($?) { & "$HOME/ghost-alice/install.cmd" } }
```

### Linux · macOS · WSL — Terminal

```bash
if [ -x "$HOME/.ghost-alice/bin/ghost-alice" ]; then "$HOME/.ghost-alice/bin/ghost-alice" update; else git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice" && bash "$HOME/ghost-alice/install.sh"; fi
```

Open the apps you use once before installing. The installer gets Core from `main` and sets up Claude Code, Codex, Antigravity and Aside wherever it finds their settings. This also covers new projects.

Check the requested action and process list before typing `y` and pressing Enter. The installer asks separately before forcing apps to quit. On Windows, if none of the verified apps has a main window, the first question may ask about force quitting. Unsaved work may be lost. Reopen the apps after installation.

[If installation stops](#if-installation-stops) · [How to answer the prompt to close apps](#close-programs-before-installation)

## Contents

- [Quick Install](#quick-install)
- [If installation stops](#if-installation-stops)
- [Install from a repository folder or release archive](#install-from-a-repository-folder-or-release-archive)
- [Close Programs Before Installation](#close-programs-before-installation)
- [Install Addons](#install-addons)
- [Install One Platform](#install-one-platform)
- [Install For A Single Project](#install-for-a-single-project)
- [Check Status](#check-status)
- [Update](#update)
- [Move Existing Work Records](#move-existing-work-records)
- [Common Commands](#common-commands)
- [Runtime And Platform Reference](#runtime-and-platform-reference)
- [Uninstall](#uninstall)
- [Troubleshooting](#troubleshooting)

## If installation stops

If Git reports `already exists`, your home folder already contains a `ghost-alice` folder. If the quick command above created it and the first installation stopped, wait for the previous installer to exit and run the command for your system below. If you do not recognize the folder, leave it in place and do not run its files.

- In PowerShell 7 on Windows, run `& "$HOME/ghost-alice/install.cmd"`.
- In Terminal on Linux, macOS or WSL, run `bash "$HOME/ghost-alice/install.sh"`.

If you previously selected specific apps or skills, see [Update](#update). If installation stopped after backing up a skill, follow the [recovery steps for that error](./troubleshooting.md#installation-stopped-after-a-skill-backup).

## Install from a repository folder or release archive

- On Windows, double-click `install.cmd` or run `.\install.cmd` in PowerShell.
- On macOS, Linux, WSL or Git Bash, run `bash install.sh`.

The installer configures the Antigravity plugin and an Aside reader for each eligible profile. On Windows, the installer starts the Aside reader in the background without opening another terminal window. The Windows Startup item opens a console at sign-in. See [what runs automatically](../reference/project-adapters.md#what-runs-automatically) for file locations and recording scope.

On Windows, `install.cmd` keeps the native wrapper path, Python 3.11+ installer contract, UTF-8 console setup, and `-NoP -EP Bypass` (short for `-NoProfile -ExecutionPolicy Bypass`). This handles PowerShell execution policy blocks and does not change the user or machine execution policy.

The Windows installer needs PowerShell 7.6 or newer. Windows PowerShell 5.1 is not supported: under an older PowerShell the installer prints the requirement and stops. Install PowerShell with `winget install --id Microsoft.PowerShell --exact`, then rerun `.\install.cmd`.

`bash install.sh` and `.\install.cmd` fetch Core from the remote Git branch `refs/heads/main` and start the downloaded installer for the detected agent platforms. The installer uses this checkout’s `origin`, or the Ghost-ALICE GitHub repository when no remote is configured.

To install v0.9.1 exactly, extract a source archive from the [v0.9.1 release](https://github.com/AidALL/ghost-alice/releases/tag/v0.9.1) or check out its Git tag. From that folder, run `bash install.sh --local-source` or, on Windows, `.\install.cmd --local-source`. The same option installs the local files from a development checkout or saved package. A later `update` fetches remote `main`.

After a successful installation, use `~/.ghost-alice/bin/ghost-alice` (Windows: `%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd`) for status, update and removal. When an installation does not finish, run the command that a reported error names; when no error names a command, resolve the reported cause and run the same command again. The Core skills this installer places, runtime and management commands execute without the development clone. The installer attempts automatic acquisition of missing Python 3.11+, Git and Node.js and explains package-manager automatic-consent flags before acquiring the first program.

Before moving or deleting a checkout, check whether installed skills link to it or rely on its policy files. Use [Update](#update) on every installed host to refresh the selected Core skills. If you name specific skills, the installer only refreshes those skills. If the checkout contains work records, [move the records](#move-existing-work-records) first.

If installation exits with code 1 and names a command under `~/.ghost-alice/versions/`, the installer has rejected an incompatible request before changing installed files or the install record. Run the exact command in a terminal, adding any `--platform` option and skill names from your request. The command fetches remote `main`, keeps the recorded install source and installs the current Core selection. If no Core skill is installed, it uses the selection saved by the interrupted command. If Git runs a hook from the checkout’s `hooks` folder, pulling the repository alone does not install Core. Run `bash install.sh` or `.\install.cmd` once.

## Close Programs Before Installation

Save your work and run the install or update command in a separate terminal. The installer uses a resource-based shutdown scope: it targets only running host processes and record-writing commands whose consumed resources intersect the files, active unfinished journals, or ledger-move dependencies affected by this operation. Unrelated running apps among Claude Code, Codex, Antigravity, and Aside are left untouched.

1. The installer lists the affected desktop apps and process IDs (PIDs) it verified. On Windows, only processes with a main window appear in the normal exit request. The installer keeps tracking processes without a window and skips this question if none have a window. Answer `y` to request normal exit. This can disconnect active sessions.
2. After requesting normal exit, the installer waits up to five seconds for the apps and their background processes to exit. It asks for explicit permission to force quit any remaining verified app processes. Only `y` at the force quit question authorizes this action for the listed PIDs. Unsaved work may be lost. Canceling leaves the remaining apps running and does not reopen apps that already quit.
3. The installer checks for remaining affected command-line programs and asks separately before stopping them. It continues only after it confirms that the listed programs have exited.

If another installation changes the registered checkout or remote while you decide whether to close apps, the installer stops before sending the shutdown request. Wait for the other installation to finish, check the source and try again.

Wait for each question before typing. The installer discards earlier keystrokes. These answers apply to each `[y/N]` question.

| Answer | Installer action |
| --- | --- |
| `y` or `yes` | Allow only the action and processes shown in this question. |
| Enter, `n`, `no` or end of input (EOF) | Cancel installation with exit code 1 before changing installed files. |
| Other input | Ask again. |

The installer classifies running processes in two stages across all four hosts before requesting exit: candidate identity (bundle ID or executable path, product metadata, package root, and parent tree) followed by pre-action verification (PID, start time, session ID, parent start order, parsed `argv`, and resource overlap). Unverified helpers remain `unknown` and are never terminated automatically. Close any running affected apps missing from the list yourself.

On macOS the installer tracks all four host bundle trees—including Codex helper bundles (`com.openai.codex`, `com.openai.codex.cli`, `com.openai.sky.app` with symlinked `Spot.app` executable resolution, `com.openai.sky.CUAService`), Claude Desktop (`com.anthropic.claudefordesktop`, kept separate from `com.anthropic.claude-code-url-handler`), Antigravity (`com.google.antigravity`), and Aside (`at.studio.AsideBrowser`)—and groups bundled helpers with their parent app. On Windows the installer keeps `Claude.exe` (`ProductName="Claude"`) separate from bundled `claude.exe` (`ProductName="Claude Code"`), recognizes `Antigravity.exe`, `Aside.exe`, `aside-daemon.exe`, `aside-memory-engine.exe`, `codex-computer-use.exe`, and `ChatGPT.exe` processes that restart Codex backends, and verifies handles before acting. Asking Windows to close a window may leave an app running in the system tray. If a process has no main window, Windows cannot deliver the window-close request.

Windows has a separate prompt for force stopping windowless `codex.exe` and `claude.exe` backends. The installer checks the start time and window state again before stopping a backend. Close other windowless programs such as record-writing commands yourself.

A newly started app requires fresh consent, even if it reuses a PID. If the installer cannot confirm an app’s identity or a process remains after the approved actions, close it yourself. At the recheck prompt, press Enter to check again or `n` to cancel. If closing a program could stop the installer or its terminal, rerun the command in an independent terminal. Resolve any reported process lookup errors before rechecking.

Noninteractive runs and automatic post-merge installations proceed only when the installer confirms that the related programs have exited. Otherwise they stop with exit code 1 without prompting or closing any programs. The post-merge hook reports the installation result without failing the Git merge.

The release that is installed asks the exit question: the downloaded release or, with `--local-source`, the installer you started. The started command passes its terminal to the downloaded release. The saved package and the per-host installation processes recheck absence before their changes without asking again or requesting exit. These checks protect installed-file changes; Python preparation and downloads may already have occurred. After installation succeeds, [moving existing work records](#move-existing-work-records) has its own question and checks.

## Install Addons

An addon is installed from its own repository or a local path with `--addon-source PATH|URL`; add `--platform` to install it to one platform.

```bash
bash install.sh --addon-source /path/to/addon-repo
```

```cmd
.\install.cmd --addon-source C:\path\to\addon-repo
```

For git URL addon sources, `--addon-tag` selects the branch or tag to clone into the local addon source cache.

## Install One Platform

The following commands install Core for one selected host among the four hosts. Add `--addon-source PATH|URL` to include an addon for Claude Code or Codex.

| Target | macOS / Linux / WSL | Windows Command Prompt / PowerShell |
| --- | --- | --- |
| Claude Code | `bash install.sh --platform claude` | `.\install.cmd --platform claude` |
| Codex | `bash install.sh --platform codex` | `.\install.cmd --platform codex` |
| Antigravity (global plugin) | `bash install.sh --platform antigravity` | `.\install.cmd --platform antigravity` |
| Aside (profile adapters) | `bash install.sh --platform aside` | `.\install.cmd --platform aside` |

To choose interactively among all four hosts:

```bash
bash install.sh --prompt-platform
```

```cmd
.\install.cmd --prompt-platform
```

<a id="install-for-a-single-project-option-2"></a>

## Install For A Single Project

The default installation already covers new and existing projects. To configure Antigravity or Aside for just one folder, use the installed `ghost-alice project` command.

```bash
~/.ghost-alice/bin/ghost-alice project install aside antigravity --project /path/to/project
~/.ghost-alice/bin/ghost-alice project doctor aside antigravity --project /path/to/project
```

```cmd
"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" project install aside antigravity --project C:\path\to\project
"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" project doctor aside antigravity --project C:\path\to\project
```

Supported project subcommands are `install`, `status`, `doctor`, `update`, `repair`, and `uninstall`, with optional `--observe`/`--no-observe` and `--intent`/`--no-intent` flags for Antigravity. See [Aside and Antigravity adapters](../reference/project-adapters.md#optional-setup-for-a-single-project) for full project-scoped details.

## Check Status

After installation, run the command for your system from any folder. It checks installed apps without changing their settings or installing Python.

Windows · PowerShell

```text
& "$HOME/.ghost-alice/bin/ghost-alice.cmd" --doctor
```

macOS · Linux

```bash
~/.ghost-alice/bin/ghost-alice --doctor
```

Claude Code and Codex report `overall: ok` when the installation checks pass. For Antigravity and Aside, read each field in the app’s summary. Use the following guide to interpret the results.

| Field | What to look for |
| --- | --- |
| `installed` | Are the managed files present? |
| `configured` | Is the integration configured? |
| `runtime_started` | Could the installer confirm that the required process started? |
| `host_adopted` | Core 0.9.1 reports `unknown`. The check cannot tell whether the app loaded the integration. |
| `recording_verified` | Core 0.9.1 reports `unknown`. The check does not inspect the contents of a conversation. |

To confirm a specific input or reply, compare the session and turn with the [stored reply trace](https://github.com/AidALL/ghost-alice/blob/main/session-intent-analyzer/references/ledger-schema.md#reply-traces). A missing link means the available evidence did not establish an association. Check the [input diagnostics](./troubleshooting.md#input-records-and-diagnostics) if you cannot find an expected entry.

For a brief listing, replace `--doctor` with `--status`. To focus on one app, use the name from [Install One Platform](#install-one-platform) after `--platform`.

The report includes missing runtime paths and available alternatives (`registered_missing`, `fallback_available`, `selected_provider`, `selection_source`). For Aside it checks the managed profile schema. For Antigravity it checks the plugin and hooks, reads `config.json` without changing it and distinguishes file presence, structure, registration, user enablement, loading and hook execution. A missing validator or an invalid plugin or hooks object fails the structure check.

For Claude Code and Codex, the check returns exit code 1 if `overall` is `error`, an unfinished addon removal left a `.removing` marker or the hook check could not finish. The `hook-rejections` line lists the count and most recent refusal for each affected session in the past 14 days, including the time, hook and reason. The list does not change `overall`.

Doctor reports the failures described in [input records and diagnostics](./troubleshooting.md#input-records-and-diagnostics). These lists do not change `overall` or the exit code. Doctor and status also report old record paths whose cleanup remains pending in existing move journals. These diagnostics do not move records, retry deletion or decide that the current files may be deleted.

## Update

If a Windows upgrade stopped with `Cannot call rmtree on a symbolic link` while removing an old skill junction, run `git pull --ff-only` in the original `main` checkout. After the pull succeeds, run `.\install.cmd` with the same host and skill options you used before. The installer reads the saved transaction and retries cleanup. Keep the rollback folder and the source checkout in place for that retry.

If your installation has no `ghost-alice` management command, open its local `main` checkout that tracks the release remote’s `main` and run `git pull --ff-only`. After the pull succeeds, run `bash install.sh` or, on Windows, `.\install.cmd`. This installs Core from remote `main` and creates the management command. If you selected individual hosts or skills, pass those selections to the installer.

To update your installed copy, run the command below from any directory. The installed command fetches `main` from the remote in the install record. That release's installer updates the Core skills already installed for each host. It works without a local clone and leaves existing addons and checkout files in place.

The installer excludes discontinued Core skills such as `jailbreak-detector` when it reads a previous selection for an update or a saved-package reinstall. If a host has only discontinued skills, the installer stops before changing the installation and names that host. Choose which available skills to install for it with `--platform` and the skill names. If the previous installation stopped after moving a skill, see [Installation stopped after a skill backup](./troubleshooting.md#installation-stopped-after-a-skill-backup).

```bash
~/.ghost-alice/bin/ghost-alice update
```

```cmd
"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" update
```

In PowerShell, run `& "$env:USERPROFILE\.ghost-alice\bin\ghost-alice.cmd" update` to update the installed copy. Replace `update` with `--doctor` or `--status` to check that installation.

To update both the files in your checkout (including `install.sh`) and your installed copy, run the following in a local checkout on `main` that tracks the release remote’s `main`. The shell starts the second command when Git fast-forwards the branch or reports that it is already up to date. If Git fails, the shell stops there.

```bash
git pull --ff-only && ~/.ghost-alice/bin/ghost-alice update
```

```cmd
git pull --ff-only && "%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" update
```

In PowerShell 7, the combined command is `git pull --ff-only && & "$env:USERPROFILE\.ghost-alice\bin\ghost-alice.cmd" update`.

When Git merges new commits in the checkout registered as the install source, the [post-merge hook](#install-source) can run before the second command. The hook attempts to install the default Core skills on every detected host. The subsequent `update` reads the selections recorded at that point. Check Git’s output for the pull result and the installer’s output for the installation result.

Running `bash install.sh` (on Windows, `.\install.cmd`) again from an ordinary checkout installs the default Core skills for the detected hosts from remote `main`. If your installation tracks a feature branch and you want to switch to `main`, append `--ref refs/heads/main` to the `update` command once. If the updater reports `Update needs its acquisition source`, the install record lacks a remote or ref. Supply both for that update. For the official repository, use `update --remote https://github.com/AidALL/ghost-alice.git --ref refs/heads/main`. After a successful update, use `update` alone.

If the install record has no remote URL, `update` uses the Ghost-ALICE GitHub repository. Pass `--remote URL` to fetch `main` from another remote. To save local edits in a Git stash before updating the checkout, see [source update recovery](./troubleshooting.md#git-update-recovery). See [installer architecture](../reference/installer-architecture.md#fixed-commands-policies-and-ledger-data) for saved-version reinstallation and ledger locations.

If a recorded Core skill has an invalid host list (`used_by`), the installer stops and identifies the installation record and skill path.

### Move Existing Work Records

After a successful installation or update, the installer checks whether work records still in use remain inside a folder used to install Ghost-ALICE. It shows that folder, the current record location and the new location at `~/.ghost-alice/session-intent`, then asks whether to move the records. The default is Yes; no separate command or migration flag is needed. Enter pressed before this question does not request a move. When several hosts share one location, the installer lists that location once.

| Answer | Installer action |
| --- | --- |
| Enter, `y` or `yes` | Request the move, then check that the affected record writers have stopped. |
| `n` or `no` | Keep the current location. |
| End of input (EOF) | Keep the current location. |
| Other input | Ask again. |

The record-movement step rechecks all four hosts (Claude Code, Codex, Antigravity, and Aside), managed participants (Context Gateway and per-profile Aside watchers), and CLI work that use the displayed records, even after the [pre-installation exit check](#close-programs-before-installation). During migration, the installer writes a persistent barrier (`~/.ghost-alice/ledger-migration-barrier.json`) so cooperating runtimes block new writes to both the old location and the new location until migration commits and services reach readiness. Keep affected programs closed while moving records. If the installer finds a writer running, press Enter after stopping it to recheck, or `n` to keep the current location. If observation fails or an uncooperative legacy writer cannot be ruled out, inspect the reported setting or process-query error before rechecking; an unknown state does not establish that a program is running. Noninteractive runs and automatic post-merge installations do not ask for new moves, but automatically finish cleanup of already accepted moves after the required checks. Run `~/.ghost-alice/bin/ghost-alice` (Windows: `%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd`) from a terminal later to request a new move through the same follow-up after installation succeeds. Doctor reports the current locations without moving them. The exit check and follow-up use Korean or English according to the terminal language; other installation progress messages can remain in English.

The installer reports installation and record movement separately. A deferred or declined move leaves the current location in use. A move error returns a nonzero exit even when the installer restores the previous location; follow the reported recovery condition before retrying. Once the migration records `committed`, ledger data at the new location is never rolled back to the old location even if service resumption is incomplete. After completing service resumption and clearing the migration barrier, the installer removes the old record folder only after verifying all seven safety conditions (retirement recorded, SQLite integrity and migrated history verified at the destination, no references from installed hosts or known projects to the old root, all unknown writers resolved, zero Gateway or Aside watchers bound to the old root, no post-snapshot modifications in the old root, and non-overlapping path identity). Core checks inputs, replies, links, origins and companion files against the saved snapshot. Project checks cover installation records, configuration and observed readers. The installer has no machine-wide project registry. Record movement is complete only when that folder is removed; restoring the previous location never deletes it. If cleanup fails, the installer preserves the new location and new writes, reports the remaining paths and cause, and retains the cleanup journal for a later installation to retry unchanged remaining files after the reported cause is resolved. Repeating the command while that cause remains can fail again. An added or changed old file, or a host, Aside watcher, or gateway still using the old location, prevents deletion. The same follow-up handles an old folder retained by an earlier installer after verifying that its records are preserved at the new location. Other retained installation artifacts are reported separately. A successful code installation alone does not establish that records moved. The [architecture reference](../reference/installer-architecture.md#fixed-commands-policies-and-ledger-data) describes the 9-step migration barrier, commit, and 7-condition cleanup rules.

Before records and settings are committed at the new location, moving the old source folder does not change the configured record path: a later request can recreate the old path and split old and new records. The installer does not search moved folders or merge those histories automatically. If it cannot confirm which source folder an installed record location belongs to, it reports that relationship as unknown and does not offer an inferred move. Declining the move, including with `n`, `no` or end of input, keeps the records in place and permits another update from the same source. The installer retains the three most recent distinct successful versions under its usual retention rules. Reinstalling a retained version requires its code to read the current install record. Keeping records under a checkout can require schema `3` of that record even if later updates use that same checkout; a retained package that reads only schema `2` then cannot be reinstalled directly. You can keep using the active installer and decide whether to move the records on a later interactive update.

### Install Source

The install record `~/.ghost-alice/installed-payload-v2.json` or `~/.ghost-alice/installed-payload-v3.json` names the development checkout used for Git hooks and work record locations. The source commit identifies the code that was installed. Install and `--repair` compare that developer origin with the requested input origin before changing installation targets. Execution uses a fixed package; the package records its input origin separately. When the recorded checkout no longer exists, for example after a fresh clone at another path, the installer records the new checkout as the install source without asking. When both checkouts exist, such as a second clone or a git worktree, the installer shows both folders. At a terminal it asks whether this checkout replaces the install source and stops unless the answer typed at the installer's terminal question is yes (the installer does not check who typed it); elsewhere it stops with exit code 2. The same applies when another command replaces the recorded checkout while the `ghost-alice` command or the installer of a saved package downloads the release; an `update` then stops with exit code 1. When the human user decides to move the installation to another checkout, run the installer there with `--adopt-source`; its first placement records that checkout as the install source. `--repair` never moves the installation: from another checkout it stops with exit code 2 and names that install command.

If the active installer's saved package is missing files, run `--repair` from a checkout that holds the same Core files, with the addon sources of the installation; that repair restores the package. `bash install.sh update` or `.\install.cmd update` replaces the package instead: the update saves the downloaded release, without addon files, as the active package and keeps the installed Core skills, and it restores a missing file only when the downloaded release has the file list of the damaged package. The active installer runs `--repair`. An installer that you start from a checkout while the active package is complete starts the active installer with this command's host, skills and addon sources and returns its exit code; it does not compare the checkout's files. When the active package states no repair for another installer or is missing files, the started installer repairs by itself, and only when its Core files and addon sources match the saved file list. The addon sources named in the command count in this comparison only when the package lost an addon file; otherwise the package's own addon files count. When they differ, it stops and names the repair from a checkout that holds the same files, and the `update` command of the started installer with its full path, which replaces the installed Core skills with the newest release and restores no addon file. The package is no input for an entry that it lost: when the active installer itself runs the repair and its package lost a Core file, it stops with exit code 1 and names the lost entry, the repair command of the registered checkout when its installer exists, and its own `update` command when the install record identifies a checkout and installed Core skills; when the package lost an addon file and the command names no addon source that holds it, repair stops with exit code 1 and names the lost entry and `--addon-source`. An installer that lost one of its own program files stops with exit code 1 and names the repair from a checkout that holds the same Core files. Repair also stops when a surviving saved file was edited. After verifying the package, repair copies missing Core skills and the missing shared support directory from it only when the install record identifies them for the selected host in the skills folder of this command's settings. When the record names the host's skills only in another folder, repair stops with exit code 1 and names that folder. Repair stops with exit code 1 and names the install command to run when one of these holds: no installer has written the install record (it is missing, has schema `1` or holds only a service registration), and an inventory (`~/.ghost-alice/install-state/<host>.json`) cannot be read; the install record names no target of the selected host, and it names no installer or the host's inventory exists; the install record names skills of the host but not its missing shared support directory. Repair also stops with exit code 1 when a file occupies the path of that directory, and keeps the file. An installation moves an inventory that it cannot read to `<host>.json.<id>.bak` beside it and continues without it. Repair keeps the recorded release commit even when the checkout contains the same files at another commit. If the entire saved version directory is gone, repair stops and names its path. If only its `version.json` file is missing, restore that version’s file list from backup. When the installation has registered a checkout with an installer and has recorded Core skills, the error includes that checkout’s `update` command to install the latest release. If that release needs the same version directory, restore the missing file list first.

Repair verifies an intact package without copying it. Before placing any skill or shared support, it checks that the package contains every recorded Core skill for the selected skills folder. It names each missing skill and exits with code 1. Settings that reach the folder through a symlink use the same recorded destinations. The repair summary includes the addon targets it restored and the occupied addon targets it left in place. An addon failure reports its reason, the addon ID or unreadable record filename, and the target path when available.

```bash
cd /path/to/new-checkout
bash install.sh --adopt-source
```

```cmd
cd C:\path\to\new-checkout
.\install.cmd --adopt-source
```

The installer sets the repository's git hook path (`core.hooksPath`, which every worktree of the repository shares) to the fixed folder `~/.ghost-alice/git-hooks`; later installations keep this setting. If it cannot write the setting or the folder, it stops before the install record or a host file changes; see [Git hook registration failure](./troubleshooting.md#git-hook-registration-failure). After a merge or pull in the install source, the post-merge hook in that folder runs the installed `ghost-alice`, which fetches `main` from the registered remote and installs it for every detected host. A merge or pull in another worktree of the same repository runs the same hook, never that worktree's own hook file; the hook prints one line and installs nothing. A worktree's own hook setting (`git config --worktree core.hooksPath`) still comes first. Only an install you run replaces the install source; a merge never does, and a merge never fails because of the hook. Removal of the last consumer of the management commands puts back the hook path from before the install, unless the path changed since.

## Common Commands

| Purpose | macOS / Linux / WSL | Windows Command Prompt / PowerShell |
| --- | --- | --- |
| List skills | `bash install.sh --list` | `.\install.cmd --list` |
| Show install state | `bash install.sh --status` | `.\install.cmd --status` |
| Run protected diagnostic | `bash install.sh --doctor` | `.\install.cmd --doctor` |
| Stash local edits and update the checkout | `bash install.sh --update-source` | `.\install.cmd --update-source` |
| Install an addon | `bash install.sh --addon-source /path/to/addon-repo` | `.\install.cmd --addon-source C:\path\to\addon-repo` |
| Selective core install | `bash install.sh task-router verification-before-completion` | `.\install.cmd task-router verification-before-completion` |
| Full uninstall | `bash install.sh --uninstall` | `.\install.cmd --uninstall` |
| Selective uninstall | `bash install.sh --platform codex --uninstall task-router` | `.\install.cmd --platform codex --uninstall task-router` |
| Clean false pending entries | `bash install.sh --platform claude --cleanup-pending` | `.\install.cmd --platform claude --cleanup-pending` |
| Project-scoped adapter | `~/.ghost-alice/bin/ghost-alice project install aside antigravity --project /path/to/project` | `"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" project install aside antigravity --project C:\path\to\project` |

## Runtime And Platform Reference

### Agent Visibility Profile

The default profile is `dynamic`. The profile controls how much governance surface is shown to the user; it does not reduce hook installation or execution, the hook log (`~/.ghost-alice/session-logs/<host>/<session>/strict-hook-output.jsonl`), audit records or Work-Impact Projection.

The profile affects whether the host receives a [Stop notice](../../architecture.md#hook-calls) for display. Silence cannot establish that a review took place.

If you see a `ghost-alice-input-id` line in Claude Code, no action is needed. The hook runner sends this line to Claude Code under every visibility profile. Core uses the identifier to match each input to its transcript entry, even when you repeat the same prompt.

| Profile | macOS / Linux / WSL | Windows Command Prompt / PowerShell |
| --- | --- | --- |
| strict | `bash install.sh --visibility strict` | `.\install.cmd --visibility strict` |
| dynamic | `bash install.sh --visibility dynamic` | `.\install.cmd --visibility dynamic` |
| minimal | `bash install.sh --visibility minimal` | `.\install.cmd --visibility minimal` |

`--agent-visibility` remains an accepted compatibility alias. Prefer `--visibility` in new docs and commands.

### Slash Commands By Platform

Ghost-ALICE installs `/visibility strict|dynamic|minimal` as a Claude Code workspace command. Every platform, including Codex, can inspect and change the same profile value through `_shared/agent_visibility_cli.py`. Codex has no `/visibility` command.

### Python Contract

The installer requires Python 3.11 or newer, including for help and listing. `install.sh` and `install.cmd` pass arguments to `_shared/installer/cli.py`. Read-only diagnostics, including `--check-commands`, `project status`, `project doctor` and Gateway launcher or detach previews, skip automatic Python setup even with leading installer options. When Python is unavailable they print a diagnostic and exit nonzero. On Windows the bootstrap checks aliases before invoking Python. It skips Store redirectors and defers automatic setup if it encounters an unknown alias provider and finds no working candidate.

Consumer Python requirements stay independent in `_shared/runtime_resolver.py`: Core, hooks, Aside, and Antigravity require Python 3.11+ with isolated `-I -B -X utf8` module loading, while the optional macOS native context gateway requires Python 3.14 or newer with a working `compression.zstd` codec. Runtime resolution prioritizes verified explicit user selection (`GHOST_ALICE_PYTHON`), then verified stable system runtimes, then the host's approved provider. It preserves stable `launch_path` links and avoids pinning ephemeral Homebrew `Cellar` or Windows `WindowsApps` versioned package paths.

New hook, watcher, and login registrations across all four hosts execute verified Python directly with `-I -B -X utf8` rather than generating `/bin/sh -c` Python-search wrappers, and Claude/Codex internal hook payloads use structured `ghost-alice-hook-invocation.v2` JSON. Every standalone Python entrypoint self-registers its verified `_shared` directory under `-I` isolated mode without consulting the current working directory or `PYTHONPATH`. Existing `0.8.0`/`0.8.1`/`0.8.2` shell-wrapped and legacy direct-Python registrations remain recognized by `status`, `doctor`, `update`, `--repair`, `uninstall`, and ledger moves. If an installed interpreter moves or becomes incompatible, `--doctor` reports the binding drift without mutating the system and `--repair` rebinds it transactionally.

Install Core first so the optional macOS context gateway can run the published `_shared` runtime. The registration command `bash install.sh gateway --codex-dir <dir> --ledger-root <dir> --state-dir <dir> --launch-agent <plist>` checks Python 3.14+ and `compression.zstd` support, writes the `Ghost-ALICE Context Gateway` launcher, launch agent (using the `v2` 8-argument `-I -B -X utf8` execution spec), `state.json`, and Codex provider blocks, then records the service. It copies no module.

On macOS, installing or updating Core automatically upgrades a registered gateway job on that runtime from the legacy `v1` 5-argument `-B` spec (direct Python or earlier launcher) to the `v2` 8-argument `-I -B -X utf8` spec with `Ghost-ALICE Context Gateway`, keeping the verified Python path, port, scope, and Codex settings while leaving a stopped gateway stopped. If `state.json` is a symbolic link, Core verifies the target and keeps the current launch command to preserve the link. To inspect the launcher separately, preview with `bash install.sh gateway launcher` and apply with `bash install.sh gateway launcher --apply`. Both macOS launchers (`Ghost-ALICE Context Gateway` and `Ghost-ALICE Aside N`) replace themselves with Python in the same process, so Activity Monitor can still show Python.

Registration and detachment preserve symlinked files and their targets. The installer checks the Codex `config.toml` provider blocks, launch agent, state and launcher before changing the service. It stops on edits or unowned files at the intended destinations. If the first registration fails and the candidate service has stopped, rollback removes the new artifacts and record entry. An uncertain stop or concurrent change preserves recovery material for review. `bash install.sh gateway detach --apply` unregisters the service and removes its launcher while keeping the state directory. If launchd runs an unregistered gateway, installation and `--repair` leave it running and print the registration command. See [Update](#update) for Core and runtime updates.

- macOS: if Homebrew is available, `brew install python3`
- Linux / WSL: available package managers such as `apt-get`, `dnf`, `yum`, or `pacman`
- Windows: `winget`, `choco`, then `scoop`

If Python 3.11+ is still unavailable during an installation command, installation stops and prints manual recovery guidance.

### PowerShell Contract

Keep the checkout path short enough for Windows to open `install.cmd`. If a deeply nested path prevents the batch file from starting, use a shorter checkout path and check that the installer prints its result. CMD can expand `%NAME%` and change embedded double quotes before Python receives the arguments.

`.\install.cmd` runs the Windows thin bootstrap with PowerShell 7 (`pwsh.exe`), and with Windows PowerShell (`powershell.exe`) when `pwsh.exe` is absent. The Windows installer needs PowerShell 7.6 or newer, the 7.6 LTS line. Under an older PowerShell, Windows PowerShell 5.1 included, it prints `PowerShell 7.6 or newer is required` with the install command `winget install --id Microsoft.PowerShell --exact` and stops with exit code 1; the installer never installs PowerShell itself. After that check, it sets UTF-8 console input and output, pre-classifies Windows Store Python aliases, prepares Python 3.11+ (skipping automatic installation for `--doctor`, `--status`, `--help`, and `--list`), and passes every argument in order to `_shared/installer/cli.py`, the same installer that `install.sh` runs, so Windows accepts the same long flags.

### Node.js Contract

Claude Code and Codex need Node.js for the `tool-checkpoint` PreToolUse gate. `_shared/runtime_resolver.py` applies the same host-specific choice to installation, diagnosis and hook execution. A valid `GHOST_ALICE_NODE` takes precedence over the registered path. An invalid explicit choice stops selection. Only Codex consults its `NODE_REPL_NODE_PATH` settings. The resolver checks executability on Windows and prefers stable paths over versioned locations. Doctor reports the registration status, fallback availability, provider and selection source.

### Platform Update Behavior

| Host | Core placement | Skill path |
| --- | --- | --- |
| Claude Code | Copy | `~/.claude/skills/` |
| Codex | Copy | `~/.agents/skills/` |
| Antigravity | Shared copy | `~/.ghost-alice/adapters/skills/` |
| Aside | Shared copy | `~/.ghost-alice/adapters/skills/` |

Every supported OS receives Core and `_shared` as copies. Editing development files does not alter installed Core; update or an explicit install publishes new code. Addon link/copy policy remains separate. An existing Codex `untrusted` setting stays unless the installer obtains confirmation for that exact project.


### Core and addon transitions

Core installation and addon removal are separate operations. A fresh Core installation supplies the instructions, input/source bindings, work and review records, and Core hooks. Updating Core without an addon option preserves an already installed addon; `--addon-skip` skips addon installation and does not request its removal.

| Operation | Command or procedure | What changes |
| --- | --- | --- |
| Install the default Core skills on Codex | `bash install.sh --platform codex` | Install all default Core skills on Codex and keep existing addons |
| Update the Core skills already installed on each host | [Run the installed update command](#update) | Read each host’s Core skill selection from the install record and keep existing addons |
| Add or update an addon | `bash install.sh --platform codex --addon-source /path/to/addon-repo` | Core plus the addon's manifest-selected skills and observational hooks |
| Remove an addon while retaining Core | `bash install.sh --platform codex --uninstall --addon <addon-id>` | Detach recorded addon hooks before removing verified addon targets |
| Remove one platform | `bash install.sh --platform codex --uninstall` | That platform's addons and Core; retain shared assets needed by other installed platforms |

Removing an addon retains Core records. Per-addon removal keeps modified files and its sidecar/removal marker for review or retry, while detaching its managed executable registrations. This is a configuration/file operation; ongoing-host adoption and cancellation of already delivered work are separate observations.

Full/platform removal archives pending merge originals and last-platform installation recovery copies under unique `~/.ghost-alice/uninstall-backup/<platform>/support-state/` directories. It keeps previous archives, source checkouts, conversation/session evidence, records at the current ledger location, audit traces and secrets. See [uninstall cleanup](./uninstall.md) for ownership and shared-file rules.

For Claude Code, the installer records which manifest-selected addon `Skill(...)` allow rules it actually added in `~/.ghost-alice/addon-permissions/claude-v2.json`. The uninstaller clears one owned occurrence and preserves preexisting rules and later duplicate rules that this installer did not add. The uninstaller preserves a legacy rule without ownership evidence for the human user to review. For Codex, the uninstaller clears unchanged owned hook trust hashes and moves surviving Core hook trust entries and the entries of hooks Ghost-ALICE did not install with their hook positions, preserving their metadata; the installer does not record who wrote the latter entries. A trust collision or configuration write failure prevents successful file removal; see [uninstall cleanup](./uninstall.md).

### Installed Surfaces

A full install deploys:

- core skills from `skill-catalog/skills.json`
- coding-convention workflow skills
- optional addon skills through `--addon-source`
- `_shared/` utilities
- platform hook settings
- Node-backed hook dispatcher assets under `~/.ghost-alice/hooks/`
- the fixed Git hook folder `~/.ghost-alice/git-hooks/`: the `post-merge` script and `repositories.json`, which keeps the previous hook path of each registered repository
- Claude Code permission allowlist
- Claude `${CLAUDE_CONFIG_DIR:-~/.claude}/CLAUDE.md` global bootstrap
- Codex `~/.codex/AGENTS.md` loader and managed `~/.codex/ghost-alice-governance.md` common contract
- Antigravity global plugin under `~/.gemini/config/plugins/ghost-alice/` (`plugin.json`, root `hooks.json`, `rules/ghost-alice.md`, `skills/ghost-alice/SKILL.md`) alongside legacy `~/.gemini/config/` compatibility files (`~/.gemini/config/config.json` is never modified)
- Aside per-profile managed `AGENTS.md` blocks and `skills/ghost-alice/` under `~/.aside/u/<N>/`, shared adapter runtime and manifest v2 under `~/.ghost-alice/adapters/`, and OS-approved sign-in items (`LaunchAgents`, `$XDG_CONFIG_HOME/autostart`, or Windows `FOLDERID_Startup`)
- the install record `~/.ghost-alice/installed-payload-v2.json` or `~/.ghost-alice/installed-payload-v3.json`: one file shared across hosts that names every install location, its source and the fingerprints of copied files, written in the same step as each placement
- `~/.ghost-alice/rollbacks/<txid>/`: the files one placement replaced (plus same-volume `.ghost-alice-install-rollback` staging for cross-volume targets), the install record as it was before, and the placement's journal; the next locked installer command restores a placement that stopped halfway through composite Gateway and Aside recovery, and [runtime state retention](../reference/repository-structure.md#runtime-state-retention) sets how many finished folders stay
- support state for install-state, pending merges, and uninstall reports

An installation that registered the optional context gateway: the install record's `service` section names the service's code root, `~/.ghost-alice/runtime/current`, and its three service files. The runtime placement (`_shared` and the companion script `session-intent-analyzer/scripts/session_intent_ledger.py`) stops the service before its files change and starts it after. The installer handles this restart during both installation and update. The install prints one `Context gateway:` line with the service's runtime root and whether the service is running. An installation an earlier installer registered gets its `service` section once from the gateway's installation receipt, at the first install, repair or uninstall.

The installer owns only the marked Ghost-ALICE block in each global rule file. It refreshes that block while preserving text outside the bootstrap. If the destination is a file without a Ghost-ALICE marker, installation leaves it unchanged, writes `<rule-file>.ghost-alice-proposed`, and status/doctor does not report the proposal as an installed global rule.

### Common Governance and Project Instructions

Ghost-ALICE common governance applies across projects and task domains for all four hosts. On a normal Codex route, the response model reads the common contract at the path rendered into the managed `~/.codex/AGENTS.md` loader; the installer writes that contract to the sibling `ghost-alice-governance.md`. Claude Code receives the common contract directly in the managed portion of `${CLAUDE_CONFIG_DIR:-~/.claude}/CLAUDE.md`. Antigravity receives a global plugin under `~/.gemini/config/plugins/ghost-alice/` (`rules/ghost-alice.md`, `skills/ghost-alice/SKILL.md`, and root `hooks.json`) pointing to `~/.ghost-alice/adapters/common-governance.md`, and Aside receives per-profile managed `AGENTS.md` blocks and `skills/ghost-alice/` pointing to the same shared contract. Project instruction files add project-specific constraints; they do not supply a second copy of the common procedures. The common contract's [Operating Model](https://github.com/AidALL/ghost-alice/blob/main/platforms/common-governance.md#operating-model) defines the precedence of instructions that the human user enters in the conversation and the constraints stated in instruction files.

```mermaid
flowchart LR
    S["Common contract source (platforms/common-governance.md)"] --> I["Installer publishes host-owned pointers and blocks"]
    I --> C["Codex loader + ghost-alice-governance.md"]
    I --> H["Claude global CLAUDE.md block"]
    I --> A["Antigravity plugin (rules, skill, root hooks.json)"]
    I --> AS["Aside profile AGENTS.md + skill + watcher"]
    C --> M["Model applies common procedures"]
    H --> M
    A --> M
    AS --> M
    P["Project-specific constraints"] --> M
    U["Objective and instructions the human user enters in the conversation"] --> M
```

If Codex cannot read the named common file, the model tells the user once that the Ghost-ALICE contract is missing and continues the user's work without writing Ghost-ALICE ledger records. On Codex, when no tool is needed, the model answers directly without reading the common file; when it is unclear whether a tool is needed, it treats the request as work and reads the common file first. Status and doctor check the loader and its declared companion together. The installer preserves text outside the bootstrap and rule files without a Ghost-ALICE marker; it refuses to replace a Codex common contract through a symlink. A proposal is not an installed contract. The installer does not change unrelated projects' instruction budgets or rewrite their local rules.


### merge-companion

When an update detects external changes in installed files, the installer isolates those candidates in a pending merge queue. External changes are changes the installer finds in installed targets after install that its records do not hold; the installer does not record who made them.

- manifest: `~/.ghost-alice/pending-merges/<platform>/manifest.json`
- backup: `~/.ghost-alice/pending-merges/<platform>/`
- install state: `~/.ghost-alice/install-state/<platform>.json`

On the next Claude Code/Codex session, the hook reports pending entries. When the human user asks to review them, or when work changes an affected skill, the response model follows `merge-companion` to ask the human user whether to merge, discard or defer each entry.

## Uninstall

Uninstall uses the installer-owned install-state manifest and removes only the Ghost-ALICE managed block from the platform global rule file. Text outside the bootstrap remains in place.

```bash
bash install.sh --uninstall
```

```cmd
.\install.cmd --uninstall
```

See [uninstall cleanup](./uninstall.md) for the full cleanup contract.

## Troubleshooting

When an update is blocked during `git pull`, a merge conflict, or an installer rerun, start with [troubleshooting](./troubleshooting.md).

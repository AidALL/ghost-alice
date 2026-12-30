# Ghost-ALICE OS

[🇺🇸 English](./README.md) | [🇰🇷 한국어](./README_ko.md)

Ghost-ALICE helps you check how Claude Code, Codex, Antigravity and Aside handled a request. Review the inputs and replies your app shared, inspect reported file paths and commands, and see which parts of the result the AI could verify.

[Website](https://aidall.github.io/ghost-alice/) · [Guides](./docs/README.md) · [Roadmap](https://aidall.github.io/ghost-alice/roadmap.html) · [Architecture](./architecture.md)

## Quick Start

Ghost-ALICE saves the text of the prompts and replies it receives from the app on your computer. These records remain after you [uninstall Ghost-ALICE](./docs/getting-started/uninstall.md).

Save your work. [Copy an install command](https://aidall.github.io/ghost-alice/#get-started). Open PowerShell on Windows or Terminal on macOS or Linux. Paste the command and press Enter. The same command updates an existing installation.

Install [Git](https://git-scm.com/downloads) first. Windows also requires [PowerShell 7.6 or later](https://learn.microsoft.com/powershell/scripting/install/installing-powershell-on-windows).

### Windows · PowerShell

```text
if (Test-Path "$HOME/.ghost-alice/bin/ghost-alice.cmd" -PathType Leaf) { & "$HOME/.ghost-alice/bin/ghost-alice.cmd" update } else { git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice"; if ($?) { & "$HOME/ghost-alice/install.cmd" } }
```

### Linux · macOS · WSL — Terminal

```bash
if [ -x "$HOME/.ghost-alice/bin/ghost-alice" ]; then "$HOME/.ghost-alice/bin/ghost-alice" update; else git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice" && bash "$HOME/ghost-alice/install.sh"; fi
```

The standard installer gets `main` (Core 0.9.2) and sets up every detected app for your user account. Claude Code, Codex, Antigravity and Aside share the same Core. This also covers projects you create later. Open each app once so it creates its settings folder.

Check the action and app list before entering `y`. On Windows, the installer skips normal exit for processes without a main window. Force quitting requires separate consent. Unsaved work may be lost. Reopen the apps after installation.

[If installation stops](./docs/getting-started/installation.md#if-installation-stops) · [Installation guide](./docs/getting-started/installation.md)

## Choose a version

| Source | How to install |
| --- | --- |
| `main` · Core 0.9.2 | Use [Quick Start](#quick-start). The installed `update` command also follows `main`. |
| [Published release v0.9.2](https://github.com/AidALL/ghost-alice/releases/tag/v0.9.2) | Extract the release archive and follow the [local source instructions](./docs/getting-started/installation.md#install-from-a-repository-folder-or-release-archive). |

## What each app records

| App | How Ghost-ALICE identifies a turn |
| --- | --- |
| Claude Code | Input hooks capture prompts. The adapter checks direct replies against the native message chain. |
| Codex | Core keeps a delivered reply even if the input is missing from an initialized ledger. It links a delegated request only when the transcript supports the connection. |
| Antigravity | The plugin matches a prompt to the user step in the transcript the app names. A repeated call for that step reuses the input ID. |
| Aside | A read-only profile reader follows eligible new Tasks conversations and excludes private and temporary tasks. |

Use the [status guide](./docs/getting-started/installation.md#check-status) to check your installation. Confirm recording separately in the session’s local records. See [project adapters](./docs/reference/project-adapters.md) for optional Antigravity and Aside setup in a single folder.

## How Ghost-ALICE handles a request

<img src="imgs/Ghost-ALICE_logo.png" alt="Ghost-ALICE OS logo" width="160">

When the response model forms or revises an interpretation for a task that requires tools, it shows you the goal and constraints it inferred. You can correct them as work proceeds. It proceeds with authorized work and stops any action that conflicts with your correction.

The model checks claims against original evidence, judges the whole answer against the goal and constraints, and submits it once. The host displays it. Core stores the reply when the adapter can verify the delivery. When review is required, an authorized reviewer [retrieves and judges that reply](./docs/reference/reply-review.md).

See the [Core architecture](./architecture.md) for the standalone flow and [session gate matrix](./docs/policies/session-gate-matrix.md) for the detailed contract.

## Addons

Run this command from the Core checkout. Replace `/path/to/addon-repo` with the local addon folder or its repository URL.

```bash
bash install.sh --addon-source /path/to/addon-repo
```

For native commands, custom addon sources, platform selection and removal, use the [installation guide](./docs/getting-started/installation.md) and [addon reference](./docs/reference/addons.md).

## Documentation Map

The [documentation index](./docs/README.md) links the paired English and Korean documents. The [GitHub Wiki](https://github.com/AidALL/ghost-alice/wiki) explains the design principles and architecture, and its [Addon Authoring](https://github.com/AidALL/ghost-alice/wiki/Addon-Authoring) page explains how to write an addon.

## Project Guarantees

- Ghost-ALICE OS is a governance operating layer for agent sessions, not a general-purpose operating system.
- The response model's `interpreted-as` record, boundaries, verification criteria, and install state are first-class surfaces.
- The installer tracks managed surfaces and avoids broad deletion when ownership cannot be proven.

The [agent visibility profile](./docs/getting-started/installation.md#agent-visibility-profile) controls how much governance output the user sees; the installation guide gives its default and each platform's command.

See [input records and diagnostics](docs/getting-started/troubleshooting.md#input-records-and-diagnostics) for when Core records input and which errors `--doctor` reports.

Full uninstall:

```bash
bash install.sh --uninstall
```

```cmd
.\install.cmd --uninstall
```

## Contributing And Validation

Before changing skills, installer behavior, or public command surfaces, read [AGENTS.md](https://github.com/AidALL/ghost-alice/blob/main/AGENTS.md). Skill changes follow the [Skill Changes](https://github.com/AidALL/ghost-alice/blob/main/CONTRIBUTING.md#skill-changes) steps of the contributing guide.

Public surface validation:

```bash
python3 scripts/validate_public_surfaces.py
```

Session gate contract validation checks the user-facing policy surfaces:

```bash
python scripts/check_skill_gate_contract.py
```

The installer compatibility groups and their commands are in the [CI Commands](./docs/policies/installer-platform-compatibility-matrix.md#ci-commands) section of the installer platform compatibility matrix.

## License

Ghost-ALICE OS project-owned source code and documentation are licensed under the Apache License, Version 2.0. See [LICENSE](./LICENSE), [NOTICE](./NOTICE), and [THIRD_PARTY_NOTICES.md](https://github.com/AidALL/ghost-alice/blob/main/THIRD_PARTY_NOTICES.md).

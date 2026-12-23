# Ghost-ALICE OS

[🇺🇸 English](./README.md) | [🇰🇷 한국어](./README_ko.md)

Ghost-ALICE lets you review which commands Claude Code and Codex ran and which files they used.

## Quick Start

Ghost-ALICE saves the text of the prompts and replies it receives from the app on your computer. These records remain after you [uninstall Ghost-ALICE](./docs/getting-started/uninstall.md).

Save your work. Open PowerShell or Terminal outside Claude Code and Codex. Copy the command for your system, paste it and press Enter. You can start in any folder.

Install [Git](https://git-scm.com/downloads) first. Windows also requires [PowerShell 7.6 or later](https://learn.microsoft.com/powershell/scripting/install/installing-powershell-on-windows).

### Windows · PowerShell

```text
if (Test-Path "$HOME/.ghost-alice/bin/ghost-alice.cmd" -PathType Leaf) { & "$HOME/.ghost-alice/bin/ghost-alice.cmd" update --ref refs/heads/main } else { git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice"; if ($?) { & "$HOME/ghost-alice/install.cmd" } }
```

### Linux · macOS · WSL — Terminal

```bash
if [ -x "$HOME/.ghost-alice/bin/ghost-alice" ]; then "$HOME/.ghost-alice/bin/ghost-alice" update --ref refs/heads/main; else git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice" && bash "$HOME/ghost-alice/install.sh"; fi
```

The installer downloads the latest files from `main` and installs Ghost-ALICE for Claude Code and Codex if it finds them. On later runs, it updates the Core skills you selected for each app, skipping discontinued skills.

When the installer lists apps, type `y` and press Enter to request a normal exit if you agree. If any apps stay open, the installer asks separately before forcing them to quit. Unsaved work may be lost. Reopen the apps after installation.

[If installation stops](./docs/getting-started/installation.md#if-installation-stops) · [Installation guide](./docs/getting-started/installation.md)

For Aside or Antigravity, see [project adapters](./docs/reference/project-adapters.md). The source command installs instructions and skills in one project. Aside can follow a selected task or new tasks in the project. Antigravity can observe events and record verified user inputs and final responses. Enable each option separately.

## Published release 0.8.0

[Release v0.8.0](https://github.com/AidALL/ghost-alice/releases/tag/v0.8.0) · [Website](https://aidall.github.io/ghost-alice/) · [Release architecture](https://github.com/AidALL/ghost-alice/blob/v0.8.0/architecture.md)

To install or update Core from `main`, copy the command for your system from [Quick Start](#quick-start) and run it as shown. See [Update](./docs/getting-started/installation.md#update) to update a local checkout separately.

Core keeps session records in SQLite. Once installed, its management command can update the Core skills selected for each host from any directory.

When Codex receives a request from another conversation, Core links the reply to the original request and its source when it can verify them. It retains the reply even if the input record is missing.

## How Ghost-ALICE handles a request

<img src="imgs/Ghost-ALICE_logo.png" alt="Ghost-ALICE OS logo" width="160">

When the response model forms or revises an interpretation for a task that requires tools, it shows you the goal and constraints it inferred. You can correct them as work proceeds. It proceeds with authorized work and stops any action that conflicts with your correction.

The model checks claims against original evidence, judges the whole answer against the goal and constraints, and submits it once. The host displays it. Core stores the reply the host supplies at Stop. When review is required, an authorized reviewer [retrieves and judges that reply](./docs/reference/reply-review.md).

See the [Core architecture](./architecture.md) for the standalone flow and [session gate matrix](./docs/policies/session-gate-matrix.md) for the detailed contract.

## Addons

An addon is installed from its own repository or a local path:

```bash
bash install.sh --addon-source <repository-or-path>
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

# Ghost-ALICE OS

[🇺🇸 English](./README.md) | [🇰🇷 한국어](./README_ko.md)

Ghost-ALICE lets you review which commands Claude Code and Codex ran and which files they used.

## Quick Start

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

If the installer asks to close apps, check the list and type `y` followed by Enter only if you agree. Reopen the apps when installation finishes.

[If installation stops](./docs/getting-started/installation.md#if-installation-stops) · [Installation guide](./docs/getting-started/installation.md)

## Version 0.6.2

[Release v0.6.2](https://github.com/AidALL/ghost-alice/releases/tag/v0.6.2) · [Website](https://aidall.github.io/ghost-alice/) · [Architecture](./architecture.md)

To install v0.6.2 exactly, run `bash install.sh --local-source` (Windows: `.\install.cmd --local-source`) in the extracted release archive or a checkout of the `v0.6.2` tag. See the [installation guide](./docs/getting-started/installation.md) for platform commands and [Update](./docs/getting-started/installation.md#update) for updating installed Core or your local checkout.

Core keeps session records in SQLite. Once installed, its management command can update the Core skills selected for each host from any directory.

## How governed work proceeds

<img src="imgs/Ghost-ALICE_logo.png" alt="Ghost-ALICE OS logo" width="160">

Ghost-ALICE records how the response model interpreted your request, which actions it planned to take and how it checked the evidence for its answer.

The response model keeps the human user's objective and constraints, performs the work that the human user's instructions authorize, and judges whether contrary evidence affects a required result or dependency. It corrects affected work when needed and preserves supported results and unresolved requirements.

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

See [troubleshooting](docs/getting-started/troubleshooting.md#intake-warning-and-doctor-lists) for the Ghost-ALICE intake warning and the doctor's intake lists.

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

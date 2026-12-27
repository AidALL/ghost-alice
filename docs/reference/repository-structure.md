# Repository Structure

[🇺🇸 English](./repository-structure.md) | [🇰🇷 한국어](../ko/reference/repository-structure.md)

[Documentation](../README.md)

This document is the repository map.
## Contents

- [Top-Level Documents](#top-level-documents)
- [Installer And Platforms](#installer-and-platforms)
- [Shared Utilities](#shared-utilities)
- [Core Governance And Runtime Gates](#core-governance-and-runtime-gates)
- [Official Docs And Policies](#official-docs-and-policies)
- [Installed Runtime State](#installed-runtime-state)
- [Runtime State Retention](#runtime-state-retention)


## Top-Level Documents

| Path | Role |
| --- | --- |
| [README.md](../../README.md) | Concise public entry point |
| [README_ko.md](../../README_ko.md) | Korean paired public entry point |
| [architecture.md](../../architecture.md), [architecture_ko.md](../../architecture_ko.md) | Paired Core responsibility and data-flow map |
| [AGENTS.md](https://github.com/AidALL/ghost-alice/blob/main/AGENTS.md) | Project loader for the current host contract |
| [Common governance](https://github.com/AidALL/ghost-alice/blob/main/platforms/common-governance.md) | Shared contract source composed with host-specific rules |
| [CLAUDE.md](https://github.com/AidALL/ghost-alice/blob/main/CLAUDE.md) | Claude Code project rule entrypoint |
| [index.html](../../index.html), [index_ko.html](../../index_ko.html) | English and Korean GitHub Pages entrypoints |
| [Reply delivery and review](./reply-review.md) | How Core links input, selection, reply text and review judgments |

## Installer And Platforms

| Path | Role |
| --- | --- |
| [install.sh](https://github.com/AidALL/ghost-alice/blob/main/install.sh) | macOS, Linux, WSL, and Git Bash thin bootstrap entrypoint (skips auto-installation on static `--doctor`, `--status`, `--help`, and `--list`) |
| [install.ps1](https://github.com/AidALL/ghost-alice/blob/main/install.ps1) | Windows thin bootstrap entrypoint for PowerShell 7.6 or newer (pre-classifies Windows Store Python aliases and skips auto-installation on static diagnostics) |
| [install.cmd](https://github.com/AidALL/ghost-alice/blob/main/install.cmd) | Windows CMD wrapper delegating to `install.ps1` |
| [platforms/claude/](https://github.com/AidALL/ghost-alice/tree/main/platforms/claude) | Claude Code global contract source |
| [platforms/codex/](https://github.com/AidALL/ghost-alice/tree/main/platforms/codex) | Codex loader and bootstrap source |
| [platforms/antigravity/](https://github.com/AidALL/ghost-alice/tree/main/platforms/antigravity) | Antigravity global 1A plugin renderer and pure-Python 6-stage validator (`platforms/antigravity/plugin.py`), direct-Python project hook builder (`project.py`), lifecycle hook runtime (`intent.py`), observer (`observe.py`), and host mechanics (`AGENTS.md`) |
| [platforms/aside/](https://github.com/AidALL/ghost-alice/tree/main/platforms/aside) | Aside read-only SQLite profile reader and watcher (`sync.py`) and host mechanics (`AGENTS.md`) |
| `_shared/installer/adapter_{model,inventory,plan,platform,transaction,install}.py` | 6-module SRP architecture for global user adapters (Antigravity 1A plugin and Aside profiles) and Option 2 `ghost-alice project` adapters |
| `_shared/installer/aside_participant.py`, `_shared/installer/participants.py` | `AsideWatcherParticipant` staged lifecycle participant and composite Gateway + Aside participant selector and journal recovery factory |
| `_shared/installer/aside_login.py` | OS-approved Aside sign-in renderer (`LaunchAgents`, `$XDG_CONFIG_HOME/autostart`, and Windows `SHGetKnownFolderPath(FOLDERID_Startup)` preserving a visible console window) |
| [hooks/](https://github.com/AidALL/ghost-alice/tree/main/hooks) | Source of the `post-merge` script that the installer writes to `~/.ghost-alice/git-hooks/` |

For the full installer architecture, read [installer architecture](./installer-architecture.md).

## Shared Utilities

| Path | Role |
| --- | --- |
| [_shared/](https://github.com/AidALL/ghost-alice/tree/main/_shared) | Helpers shared by installers, runtimes, and skills |
| `_shared/binding_validation.py` | Zero-regex shared validation primitives (`ProfileId`, canonical UUID, SHA-256 hex, duplicate JSON key rejection), isolated `-I` `_shared` path bootstrap, and pre-write environment binding conflict checks |
| `_shared/runtime_resolver.py` | Unified host-isolated Python and Node runtime resolver separating Core/hooks/Aside/Antigravity (Python 3.11+) from Context Gateway (Python 3.14+ with `compression.zstd`), avoiding ephemeral Homebrew `Cellar` and Windows `WindowsApps` versioned paths via `stable_launch_path`, classifying Windows App Execution Aliases in five ways, and eliminating Codex-to-Claude Node fallback bleed |
| `_shared/service_exec_spec.py` | Shared versioned macOS managed-service execution specs (`v1` 5-argument `-B` and `v2` 8-argument `-I -B -X utf8` for Gateway, rejecting Aside 6-argument `-I -B` on Gateway) |
| [_shared/secrets/](https://github.com/AidALL/ghost-alice/tree/main/_shared/secrets) | External credential lookup helpers |
| [_shared/mcp/](https://github.com/AidALL/ghost-alice/tree/main/_shared/mcp) | MCP installation helpers |
| [scripts/](https://github.com/AidALL/ghost-alice/tree/main/scripts) | Catalog, validation, installer compatibility, public surface verification scripts, and the thin `project_adapters.py` compatibility wrapper |

## Core Governance And Runtime Gates

| Path | Role |
| --- | --- |
| [session-intent-analyzer/](https://github.com/AidALL/ghost-alice/tree/main/session-intent-analyzer) | Guides the response model in recording its `interpreted-as` record and the objective, scope, constraints, decisions, open questions and acceptance criteria in the intent ledger; each item's source label names its origin, and an item without a source label has no recorded origin |
| [task-router/](https://github.com/AidALL/ghost-alice/tree/main/task-router) | Guides the response model in reading its exact `interpreted-as` record and selecting current work and skills |
| [boundary-contract/](https://github.com/AidALL/ghost-alice/tree/main/boundary-contract) | Guides the response model in writing its boundary contract: the objective that the human user's instructions set; the allowed targets and actions, phase and resource limits that the response model declares within the work that those instructions authorize; the prohibited paths, layers and actions, whether the human user prohibited them, the project instructions prohibit them or the response model excluded them as its self-declared narrower limit; acceptance criteria and stop conditions |
| [coding-convention/](https://github.com/AidALL/ghost-alice/tree/main/coding-convention) | Development workflow family |
| [skill-catalog/](https://github.com/AidALL/ghost-alice/tree/main/skill-catalog) | The skill catalog `skills.json` generated from each `SKILL.md` frontmatter and its schema `schema.json`, and the addon manifest schema `addon-schema.json` |
| [_shared/stop_notice.py](https://github.com/AidALL/ghost-alice/blob/main/_shared/stop_notice.py) | The Stop handler assigns an `observation_id` per invocation, extracts the supplied reply once and calls the checker and ledger writer separately. The runner records the resulting `stop_notice` and host output in one log row. |
| [_shared/native_completion.py](https://github.com/AidALL/ghost-alice/blob/main/_shared/native_completion.py) | `assess_stop` reads the input and work selection, checks report format and returns findings and declared follow-up. |
| [session-intent-analyzer/scripts/session_intent_ledger.py](https://github.com/AidALL/ghost-alice/blob/main/session-intent-analyzer/scripts/session_intent_ledger.py) | The ledger writer stores each reply observation and any confirmed links. The reader retrieves a reply by `reply_key` within its host and session. |
| [_shared/completion_assessment.py](https://github.com/AidALL/ghost-alice/blob/main/_shared/completion_assessment.py) | Core retrieves the specified reply and its reviews, prepares claim references and records the reviewer's judgments for that reply and its original selection. |

## Official Docs And Policies

| Path | Role |
| --- | --- |
| [official-docs/derived/](https://github.com/AidALL/ghost-alice/tree/main/official-docs/derived) | Public contributor compliance procedures; long-form philosophy lives in the Wiki |
| [docs/policies/](https://github.com/AidALL/ghost-alice/tree/main/docs/policies) | English runtime, platform, and evaluator policy documents |
| [docs/ko/policies/](https://github.com/AidALL/ghost-alice/tree/main/docs/ko/policies) | Korean editions of the policy documents |

## Installed Runtime State

These paths live outside the repository under the user's home directory.

| Path | Role |
| --- | --- |
| `~/.ghost-alice/install-state/` | Platform install-state manifests |
| `~/.ghost-alice/adapters/` | Shared adapter common contract, Core skills copy, `manifest.json` v2 (`launchers` and `login_roots`), `bin/intent.py`, `bin/aside_sync.py`, and macOS `Ghost-ALICE Aside N` launchers |
| `~/.ghost-alice/ledger-migration-barrier.json` | Persistent 9-step ledger migration barrier active only during ledger migration |
| `~/.ghost-alice/pending-merges/` | The installer's protected backups of external changes: changes it finds in installed targets after install that its records do not hold; the installer does not record who made the changes |
| `~/.ghost-alice/uninstall-reports/` | Uninstall reports |
| `~/.ghost-alice/secrets.env` | Standard credential helper storage |
| `~/.agents/skills/` | Codex user skill copy install target |
| `~/.claude/skills/` | Claude Code skill install target |
| `~/.gemini/config/plugins/ghost-alice/` | Antigravity global 1A plugin (`plugin.json`, root `hooks.json`, `rules/ghost-alice.md`, `skills/ghost-alice/SKILL.md`); `~/.gemini/config/config.json` remains user-owned and read-only |
| `~/.aside/u/<N>/` | Aside numeric profile managed `AGENTS.md` block and `skills/ghost-alice/`; `state.db`/`-wal`/`-shm` remain Aside-owned and read-only |
| OS-approved Aside login root | `~/Library/LaunchAgents/org.ghost-alice.aside.<N>.plist` (macOS), `$XDG_CONFIG_HOME/autostart/ghost-alice-aside-<N>.desktop` (Linux), or `SHGetKnownFolderPath(FOLDERID_Startup)/Ghost-ALICE Aside <N>.cmd` (Windows) |

The platform installation supplies common governance for every project across all four equal hosts. The Codex managed loader names `~/.codex/ghost-alice-governance.md`, Claude's managed global `CLAUDE.md` contains the common contract, Antigravity's global 1A plugin (`~/.gemini/config/plugins/ghost-alice/`) and Aside's profile `AGENTS.md` blocks point to `~/.ghost-alice/adapters/common-governance.md`. Project instruction files supply project-specific constraints. The [installation guide](../getting-started/installation.md#common-governance-and-project-instructions) describes the source, installation and model handoffs.

## Runtime State Retention

`_shared/state_retention.py` names the files and folders a Core installation creates under `~/.ghost-alice` and the four host folders, and each item's retention rule. Writers apply bounded log rules when they write. Concurrent appenders acquire an exclusive lock on a separate sibling `<filename>.lock` file rather than locking the log file itself, avoiding Windows mandatory-lock conflicts during rotation and replacement. Failed best-effort log maintenance records a line in `~/.ghost-alice/state-retention-failures.jsonl` and lets the writer continue; that file keeps its last 500 lines and `--doctor` reports it. On Windows, a writer that cannot acquire the required lock within two seconds leaves the log untouched and reports the failure through a separately locked diagnostic file when possible. On POSIX, a writer that times out appends without applying retention and records the wait. A file system that refuses `flock` permits unlocked appends. Writers report incomplete log appends when possible. Staging-folder cleanup failures use the same diagnostic file. Required retirement and obsolete-copy cleanup follow their [owning procedure](installer-architecture.md#retirement-and-final-cleanup), which reports incomplete work to the caller. The retention table's `retired-assets` entry uses the naming-only method `owner-completed`; `state_retention.apply()` does not delete those copies. Policy registration never grants permission to mutate excluded user-owned files (`~/.gemini/config/config.json`, other Antigravity plugins, Aside `state.db`/`-wal`/`-shm`, and Aside Browser `User Data`). Tests check that created paths have a table entry and that automatic deletion rules have a writer that applies them.

| Path | Rule | Applied by |
| --- | --- | --- |
| `~/.ghost-alice/session-logs/<host>/<session>/` | Session folders whose hook log is older than 14 days are removed in every host folder, oldest first, at most 50 per call | The first hook log row of a new session |
| `~/.ghost-alice/io-trace.jsonl` | Past 10,000 lines, the last 5,000 stay | Each io-trace row |
| `~/.ghost-alice/install/` | The latest successful run per retained code package, plus a baseline of the last 30 failed, interrupted or unclassified runs. Each run pairs a log with its event trace. Final cleanup protects the current pair, so that second group may temporarily contain 31 runs. | The installer, before it opens a new log and after it records the final result |
| `~/.ghost-alice/install-state/<host>-events.jsonl` | Past 5 MB it becomes the one previous file | Each publish failure or retirement event |
| `~/.ghost-alice/rollbacks/` | `owner-completed`: remove unchanged managed originals without current dependencies; preserve unfinished recovery and external changes | [Completed-publish cleanup](installer-architecture.md#successful-code-versions) after a successful full or partial Core installation |
| `~/.ghost-alice/versions/` | Three distinct successful code versions, including the current version; identify any active or modified versions retained beyond that limit | [Successful-source owner](installer-architecture.md#successful-code-versions) after completed-publish cleanup |
| `~/.ghost-alice/deprecated-skill-backups/`, `~/.claude/retired-command-backups/` | `owner-completed`: the owner deletes copies whose completion evidence resolves recovery and review; incomplete, modified and unidentified copies stay | [Final cleanup owner](installer-architecture.md#retirement-and-final-cleanup) |
| `~/.ghost-alice/uninstall-reports/` | The newest 30 reports | The uninstall, before it writes a report |
| `~/.ghost-alice/context-gateway/usage.jsonl` | Past 20 MB it becomes the one previous file | Each gateway event |
| `~/.ghost-alice/context-gateway/service.log` | Past 5 MB it is copied to `service.log.1` and emptied, because launchd keeps it open for the service | The gateway, when it starts |
| `~/.ghost-alice/context-gateway/backups/` | The newest 5 registrations and the backup the install record names | Each committed gateway registration |
| `settings.json.bak*` and `hooks.json.bak*` in the host folders | The newest 3 | Each hook settings write |
| `~/.ghost-alice/adapters/**`, `~/.gemini/config/plugins/ghost-alice/**`, `~/.aside/u/*/AGENTS.md`, `~/.aside/u/*/skills/ghost-alice/**`, OS-approved Aside login items | `overwrite`: managed adapter runtime, Antigravity 1A plugin (and legacy compatibility files), Aside profile blocks/skills, and sign-in items (`LaunchAgents`, `$XDG_CONFIG_HOME/autostart`, `Startup`) | User-adapter sync (`adapter_transaction`) |
| `~/.ghost-alice/ledger-migration-barrier.json` | `owner-completed`: blocks writes to old and new ledgers during the 9-step migration and clears only after post-commit readiness | Ledger migration owner (`installer.transaction.migrate_ledger`) |
| `{claude_skills,codex_skills,runtime/current}/.ghost-alice-install-rollback/**` | `owner-completed`: same-volume rollback staging created when a publish destination crosses a filesystem volume boundary (`EXDEV`) | `install_transaction.ReplacementBatch` cleanup and recovery |
| Sibling `*.lock` files beside session logs, `io-trace.jsonl`, `state-retention-failures.jsonl`, install-state events, and gateway usage | `overwrite`: lock coordination files kept separate from rotated log files | `state_retention.append` and `_record_failure` |

A file far past its limit keeps only its newest part, up to the limit, as the previous file. The gateway records each request field as its item count, byte total and counts by type and role, records one usage value per usage event, and names in `response-end` how the response ended: `completed`, `client-closed` or `upstream-closed`. A client that closes its connection leaves that result instead of a traceback in `service.log`. Install records, the Git hook files, host settings, installed skills and the runtime are overwritten in place. The retention program preserves uninstall backups under `~/.ghost-alice/uninstall-backup/<host>/support-state/` and pending merge copies that can hold external changes. Retirement copies follow the owner-completed rule above. The Core ledger uses the root named in the session receipt. New installations default to `~/.ghost-alice/session-intent/`; existing explicit roots remain until migration. The retention owner classifies the default subtree as `user-kept` and does not delete ledger rows or their original evidence.

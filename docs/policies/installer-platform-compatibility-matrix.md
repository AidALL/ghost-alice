# Installer Platform Compatibility Matrix

[🇺🇸 English](./installer-platform-compatibility-matrix.md) | [🇰🇷 한국어](../ko/policies/installer-platform-compatibility-matrix.md)

[Documentation](../README.md)

This document is the compatibility test contract for the Ghost-ALICE installer. Each row states a required behavior and names the test or validation that verifies it. The [Core architecture](../../architecture.md) describes the responsibilities and return paths.

## Contents

- [Runtime Contract](#runtime-contract)
- [Agent Hook Runtime Contract](#agent-hook-runtime-contract)
- [Hook Message Semantics](#hook-message-semantics)
  - [task-router](#task-router)
  - [session-intent-analyzer](#session-intent-analyzer)
  - [pending merge precheck](#pending-merge-precheck)
  - [completion-reminder](#completion-reminder)
- [Shell Matrix](#shell-matrix)
- [CI Commands](#ci-commands)


## Runtime Contract

| Area | Contract | Test owner |
| --- | --- | --- |
| Python runtime | Python 3.11+ accepted, no upper bound, no future-version allowlist for Core, hooks, Aside, and Antigravity; Context Gateway separately requires Python 3.14+ with working `compression.zstd` via `_shared/runtime_resolver.py` | `scripts/run_installer_compat_tests.py`, `scripts.tests.test_install_runtime_detection`, `_shared.test_runtime_resolver`, `_shared.test_gateway_exec_spec` |
| Python bootstrap | Default install path attempts package-manager Python setup before aborting; read-only static diagnostics (`--doctor`, `--status`, `--help`, `--list`) never auto-install Python in `install.sh` or `install.ps1` | `scripts.tests.test_install_runtime_detection`, `scripts.tests.test_thin_shells`, `_shared.test_runtime_resolver` |
| Python and Node lookup | `python`, `python3`, `python3.*`, 5-way Windows App Execution Alias classification separating working aliases (such as `pwsh.exe`) from `Microsoft.DesktopAppInstaller` Store redirectors, `stable_launch_path` avoiding Homebrew `Cellar` and Windows `WindowsApps` versioned path pinning, host-isolated Node resolution removing Codex-to-Claude fallback bleed, PATH with spaces | `scripts.tests.test_install_runtime_detection`, `_shared.test_runtime_resolver`, `_shared.test_runtime_config` |
| Encoding and direct Python | UTF-8 mode forced for shell entrypoints and native wrappers; all four hosts' new hooks, watchers, and gateway specs invoke verified Python directly with `-I -B -X utf8` (zero `/bin/sh -c` search wrappers), Claude/Codex internal payloads use structured `ghost-alice-hook-invocation.v2` JSON, 3-format parser recognizes `legacy_shell_v1`, `legacy_direct_python_v1`, and `direct_python_isolated_v2`, and Phase A modules use zero hand-written regexes | `scripts.tests.test_install_ps1_encoding`, `scripts.tests.test_install_cmd_wrapper`, `_shared.test_binding_validation`, `_shared.test_hook_definitions`, `_shared.test_hook_definitions_v2`, `_shared.test_direct_python_hooks`, `_shared.test_aside_login`, `_shared.test_gateway_exec_spec` |
| Cross-volume rollback, login roots, and 9-step ledger barrier | Same-volume `.ghost-alice-install-rollback` on cross-volume `EXDEV`, OS-approved Aside login roots (`FOLDERID_Startup` with visible Windows console window, `$XDG_CONFIG_HOME/autostart`, `LaunchAgents`), sibling `.lock` retention files, composite Gateway+Aside participant recovery with persisted `recovery_state` checkpoints, 9-step persistent `ledger-migration-barrier.json`, and 7-condition retired ledger A cleanup | `_shared.test_migration_barrier_and_recovery`, `_shared.test_aside_srp_and_participant`, `_shared.test_4host_cli_hosts_and_move`, `_shared.test_state_retention` |
| 5-state independent verification | Diagnostics report `installed`, `configured`, `runtime_started`, `host_adopted`, and `recording_verified` independently across all four equal hosts | `_shared.test_direct_python_hooks`, `_shared.test_4host_cli_hosts_and_move`, `scripts.tests.test_antigravity_plugin_and_intent` |
| User home paths | spaces and non-ASCII HOME fixtures stay supported | `scripts.tests.test_installer_asset_inventory`, installer integration tests |
| PSScriptAnalyzer optional | PSScriptAnalyzer optional; parser/static tests are the minimum gate when the module is absent | local full validation |
| Public surface parity | Claude command wrappers stay aligned with `skill-catalog/skills.json` targets; README keeps its required headings and commands; index.html keeps its repo-root links | `scripts/validate_public_surfaces.py`, `scripts/run_installer_compat_tests.py --group public-surface-contract` |
| Ghost-ALICE fresh clone install policy | A fresh `AidALL/ghost-alice` clone plus install fetches remote `refs/heads/main`. In an extracted release archive or tagged checkout, `--local-source` installs that folder’s files. The installed `update` command fetches remote `main`. | `scripts.tests.test_installer_version_handoff`, `_shared.test_installer_source` |
| Upgrade from v0.5.1 | After a local `main` checkout fast-forwards to the release, running its installer updates both detected hosts, records the installed commit and preserves unrelated host settings. | `scripts.tests.test_installer_version_handoff.OfficialReleaseUpgradeTests` |
| Windows skill junction upgrade and retry | When an upgrade replaces a junction with a copy, cleanup preserves the source files and any junction another host still uses. After a v0.6.0 cleanup failure, running the current installer retries cleanup once the junction is unused. If the user accepts a proposed move of checkout-based work records, the moved ledger returns the same input ID. | `scripts.tests.test_installer_version_handoff.DirectoryLinkUpgradeTests`, `_shared.test_install_transaction_publish.DirectoryLinkCleanupTests` |
| Discontinued skills | If the user deleted a skill folder and no move is pending, the installer clears only that host’s records for the discontinued skill. After an interrupted move, the installer verifies the backup before resuming cleanup. If the backup has changed, it preserves the files and returns exit code 1. | `scripts.tests.test_installer_default_auto.RetiredSkillUpgradeTests` |
| Installed Claude permissions | Cleanup removes only managed stale checkout path allow rules and the `Skill(<name>)` permissions of retired skills. | `_shared.test_install_hooks.TestInstallHook`, `_shared.test_installed_hook_cleanup` |
| Agent visibility profile | The [agent visibility profile](../getting-started/installation.md#agent-visibility-profile) section gives the default, the allowed values, the `--visibility` flag and the `--agent-visibility` alias. Native wrapper compatibility aliases remain implementation-test coverage. The profile does not change generated hook command contracts. | `_shared.test_runtime_config`, `_shared.test_hook_profile_gate`, `_shared.test_install_hooks`, `scripts.tests.test_install_status_contract` |
| Agent visibility runtime command surface | [Slash commands by platform](../getting-started/installation.md#slash-commands-by-platform) gives each platform's command. Documentation must not present `/visibility` as a Codex command. | `scripts.tests.test_install_status_contract` |

## Agent Hook Runtime Contract

The Ghost-ALICE installer does not treat hook files as sufficient merely because they exist. It also synchronizes the managed hook entries and the platform permission policy with the current repository contract. When the command of an existing managed hook entry differs from the command the installer generates, the installer replaces that entry. The agent visibility profile must not relax missing or drift judgments.

[Responsibilities and flow](../../architecture.md#responsibilities-and-flow) assigns the recording and authentication of work and judgments to Core code. An addon registers observational hooks at its declared native events, and the Core runner never lets them block the host.

Runtime live smoke follows [live-smoke-regression](live-smoke-regression.md#purpose), which runs one small request on each claimed installed target and lists the signals it observes.

| Platform | Runtime surface | Contract | Regression owner |
| --- | --- | --- | --- |
| Claude Code | `${CLAUDE_CONFIG_DIR:-~/.claude}/CLAUDE.md`, `settings.json` hooks, and `permissions.allow` | Install the self-contained `platforms/claude/CLAUDE.md` managed block so arbitrary-working-directory sessions receive the common contract and the hookless fallback. Preserve markerless user-owned files through a proposal that does not count as installed. New hooks invoke verified Python directly (`-I -B -X utf8`) with structured `ghost-alice-hook-invocation.v2` payloads and 3-tier ownership classification preserving non-owned hooks (such as `iterm2/cc-status`) and host-isolated Node resolution. The installer writes `Skill(<name>)` allow rules into Claude Code settings for the full set of installed Ghost-ALICE skills, writing Core skill rules on every install run; a shortened allowlist that covers only the core gate skills is insufficient. | `scripts.tests.test_global_rule_blocks`, `scripts.tests.test_validate_entrypoints`, `scripts.tests.test_install_status_contract`, `_shared.test_install_hooks.TestInstallHook`, `_shared.test_direct_python_hooks` |
| Codex | `~/.codex/hooks.json`, `~/.codex/config.toml`, bootstrap `AGENTS.md` | Because there is no visible Skill tool, required gates are recorded through `SKILL.md` read plus workflow execution. New hooks invoke verified Python directly (`-I -B -X utf8`) with structured v2 payloads, atomic `hooks.json`+`config.toml` trust preservation, and host-isolated Node resolution; optional macOS Context Gateway uses versioned `service_exec_spec` (`v1` 5-arg `-B` and `v2` 8-arg `-I -B -X utf8`, rejecting Aside 6-arg `-I -B`). Hook event names in `hooks.json` are install-surface configuration, not runtime firing proof; gate-completion claims require observed hook payload evidence, runtime smoke, or the hookless/manual fallback wording. `tool-checkpoint` payloads are installation and drift verification targets; external-tool evidence selection follows the verification reference when a claim needs it. Windows native Codex gets separate smoke for actual hook payload firing and `SKILL.md` read records. | `_shared.test_install_hooks`, `_shared.test_direct_python_hooks`, `_shared.test_gateway_exec_spec`, `scripts.check_skill_gate_contract`, Windows native live smoke |
| Antigravity | Global 1A plugin under `~/.gemini/config/plugins/ghost-alice/` (`plugin.json`, root `hooks.json`, `rules/ghost-alice.md`, `skills/ghost-alice/SKILL.md`), legacy `~/.gemini/config/` compatibility, and Option 2 `ghost-alice project` CLI | The default installer registers the global 1A plugin with direct verified Python `-I -B -X utf8` hooks; pure-Python 6-stage verification inspects `~/.gemini/config/config.json` read-only and never mutates it. `intent.py` enforces canonical UUID host-scoped `conversationId`, bounded transcript retry, `pending`/`emitted` receipt persistence, `USER_CANCELED`/`ERROR` terminal markers, `UNRESOLVED` preservation on truncated transcripts or active continuations, and turn deduplication across global and project hooks. | `scripts.tests.test_antigravity_plugin_and_intent`, `scripts.tests.test_global_adapters`, `scripts.tests.test_ag_global`, `scripts.tests.test_project_adapters` |
| Aside | `~/.aside/u/N/AGENTS.md`, profile skill, OS-approved sign-in item, and Option 2 `ghost-alice project` CLI | Canonical `ProfileId` validation, direct `-I -B -X utf8` local reader started at installation and OS-approved sign-in (`LaunchAgents` + `Ghost-ALICE Aside N`, `$XDG_CONFIG_HOME/autostart`, or Windows `FOLDERID_Startup` with visible console window), `AsideWatcherParticipant` staged lifecycle and composite recovery, virtual home ownership and pre-write binding checks, cursor preservation on SQLite locks/mismatches, and continuity for `tasks-page` and staged `new-tab` turns across restarts. | `_shared.test_aside_srp_and_participant`, `_shared.test_aside_login`, `scripts.tests.test_global_adapters`, `scripts.tests.test_aside_profile`, `scripts.tests.test_aside_sync` |

The Codex managed loader declares the installed `~/.codex/ghost-alice-governance.md` as the common instruction source. Work reads that source together with project-specific constraints; a direct answer uses the loader's no-tool rule. Status and doctor require the declared companion regardless of prose headings. The installer does not increase unrelated projects' instruction budgets. User-owned governance files remain protected, and a symlink at the Codex common-contract path prevents replacement. See [common governance and project instructions](../getting-started/installation.md#common-governance-and-project-instructions).

## Hook Message Semantics

### task-router

The common contract's [Work Selection](https://github.com/AidALL/ghost-alice/blob/main/platforms/common-governance.md#work-selection) section sets whether an input gets a direct answer or follows task-router as work.

### session-intent-analyzer

The installer registers session-intent-analyzer as the sole Core code input intake hook for the host's prompt-submit event (`UserPromptSubmit`) and as the SessionStart session-receipt hook. The host runs the prompt-submit event's hooks when a prompt is submitted; the event name does not show who sent the prompt. The session gate matrix's [Session Intent Ledger Contract](session-gate-matrix.md#session-intent-ledger-contract) owns how Core code's input intake records a prompt the host delivers under the user role.

### pending merge precheck

[merge-companion](https://github.com/AidALL/ghost-alice/blob/main/merge-companion/SKILL.md#entry-and-activation) sets what the SessionStart pending-merge report means and when the response model checks the manifest and reviews its entries.

### completion-reminder

[Hook calls](../../architecture.md#hook-calls) describes Core code's Stop script, and [Evidence and native delivery](../../architecture.md#evidence-and-native-delivery) describes the checks before delivery. The [reply review guide](../reference/reply-review.md) explains who can record judgments after delivery.

The hook runner removes the block, stop and permission-decision controls from the JSON output of every hook it runs and reports block, stop, deny and ask requests in `systemMessage`; it turns a hook's exit code 2 into a non-blocking exit code 1, and the hook log keeps the original code. [Verification-before-completion](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/SKILL.md) owns claim scope and control formats. Its [review reference](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/references/response-review.md) owns recording recovery and delivery; [tool output semantics](tool-output-semantics.md#review-output-and-continuation) names returned states. Installer tests check the registered hook payloads and platform mappings, not the truth of model judgments.

## Shell Matrix

| Environment | Required coverage | Automation |
| --- | --- | --- |
| macOS bash 3.2 | `install.sh` parse and targeted install/status flows | local macOS full validation |
| modern bash | Linux/GitHub Actions `install.sh` smoke and unittest integration | `ci.yml` job `Public validation` |
| zsh invocation | `zsh install.sh` re-execs under bash before bash-only syntax runs, then runs the Python installer `_shared/installer/cli.py` | `scripts.tests.test_installer_compat_matrix` |
| Linux bash | `install.sh --platform codex --skip-source-health task-router` fixture | `scripts.tests.test_install_preflight_quarantine` |
| WSL | same as Linux bash, with Windows path boundary smoke | manual or Windows CI |
| Git Bash | copy-mode fallback, Codex hook config through `~/.codex/hooks.json`, forced UTF-8 locale and Python UTF-8 mode | runtime detection and Codex hook config tests |
| Windows update command | When an update replaces `ghost-alice.cmd`, the running command returns the PowerShell exit code to its caller. It does not start PowerShell again if the replacement uses different line endings. | `scripts.tests.test_thin_shells.ThinInstallCmdTests` |
| Desktop exit on Windows, macOS and Linux | Resource-based shutdown scope intersects changed targets, active journals, and ledger-move dependencies with 2-stage verified processes across all four equal hosts (Claude Code, Codex including macOS helper bundles and `Spot.app` symlinks, Antigravity, and Aside). Unrelated apps and unverified `unknown` helpers are never terminated. With consent, the installer requests normal exit first and requires separate consent to force quit surviving verified instances. New instances require new consent, and the interactive installer rechecks the registered source before requesting shutdown. | `_shared.test_4host_cli_hosts_and_move`, `_shared.test_installer_hosts_preservation_diagnostics.WriterObservationTests`, `_shared.test_installer_hosts_preservation_diagnostics.WriterTerminationTests`, `_shared.test_installer_cli.CandidateHandoffTests` |
| Codex hook trust on Windows | The installer uses the Windows path to `hooks.json` in `hooks.state`. Upgrades migrate existing keys and preserve disabled hooks and user trust decisions. Tests cover changes to hook order, ledger moves and removal. | `_shared.test_install_hooks.TestCodexUnixHookConfig`, `_shared.test_installed_hook_cleanup.InstalledHookCleanupTests`, `_shared.test_codex_hook_removal_trust`, `_shared.test_install_destination` |
| Windows native Codex hook smoke | Native Windows Codex installer path `.\install.cmd --platform codex` writes Codex bootstrap, `hooks.json`, and `config.toml` with hooks enabled; live smoke observes hook payload firing | `scripts.tests.test_install_status_contract`, `docs/policies/live-smoke-regression.md` |
| Windows visibility preference smoke | Native wrapper visibility forwarding reaches `_shared/install_hooks.py --visibility`; visibility aliases remain accepted as compatibility coverage, and status reports hook state and runtime profile separately | `scripts.tests.test_install_status_contract`, Windows PowerShell/CMD live smoke |
| Windows PowerShell 5.1 | Not supported. `install.ps1` keeps a UTF-8 BOM and Windows PowerShell 5.1 syntax (`PSUseCompatibleSyntax` with target 5.1) so that 5.1 reaches its first statement, which prints `PowerShell 7.6 or newer is required` with `winget install --id Microsoft.PowerShell --exact` and exits 1 | `scripts.tests.test_thin_shells`, `scripts.tests.test_install_ps1_encoding`, `scripts.tests.test_powershell_static_analysis` |
| PowerShell 7 | The 7.6 LTS line is the baseline: `install.ps1` runs under PowerShell 7.6 or newer and stops older 7.x with the same requirement; the installer installs no PowerShell. It sets UTF-8 console I/O, pre-classifies Windows Store Python aliases before launching Python, prepares Python 3.11+ only for mutating commands (skipping auto-install on `--doctor`, `--status`, `--help`, and `--list`), turns the earlier PowerShell parameter names into the cli flags, passes every argument in order to `_shared/installer/cli.py` and returns that exit code | `scripts.tests.test_thin_shells` (runs `install.ps1` where `pwsh` exists, as on the CI runner), `scripts.tests.test_powershell_static_analysis`, `_shared.test_runtime_resolver` |
| CMD wrapper | Runs `install.ps1` with `pwsh.exe` or uses `powershell.exe` to print the version requirement if `pwsh.exe` is absent. The wrapper sets UTF-8, forwards the arguments parsed by CMD and returns the PowerShell exit code. The calling shell can expand variables, change quoting or fail to open a long batch path before the installer starts. Python provides options and help. | `scripts.tests.test_install_cmd_wrapper`, `scripts.tests.test_thin_shells` |

## CI Commands

Minimum cross-platform Python gate:

```bash
python3 -m pip install pytest
python3 scripts/run_installer_compat_tests.py
```

The `shared-all` group runs shared unittest discovery and the pytest functions in `_shared/test_install_destination.py`; either execution failing fails the group.

Without `--group`, `scripts/run_installer_compat_tests.py` skips each focused group whose `within` field names another group. The named group already runs every test module of the focused group, so each test module runs once. Name a focused group with `--group` to run it alone.

Focused groups:

```bash
python3 scripts/run_installer_compat_tests.py --list
python3 scripts/run_installer_compat_tests.py --group installer-runtime-detection
python3 scripts/run_installer_compat_tests.py --group public-surface-contract
python3 scripts/run_installer_compat_tests.py --group installer-status-contract
python3 scripts/run_installer_compat_tests.py --group installer-powershell-static
```

Optional analyzer coverage is exposed through the `installer-powershell-static` group above; direct analyzer invocation is intentionally not part of public install guidance.

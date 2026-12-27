# 인스톨러 플랫폼 호환성 매트릭스

[🇺🇸 English](../../policies/installer-platform-compatibility-matrix.md) | [🇰🇷 한국어](./installer-platform-compatibility-matrix.md)

[문서 목록](../README.md)

이 문서는 Ghost-ALICE 인스톨러의 호환성 테스트 계약입니다. 각 행은 요구 동작을 기술하고, 그 동작을 검증하는 테스트나 검증 절차를 지정합니다. 책임과 반환 경로는 [Core 아키텍처](../../../architecture_ko.md)가 설명합니다.

## 목차

- [런타임 계약](#런타임-계약)
- [에이전트 훅 런타임 계약](#에이전트-훅-런타임-계약)
- [훅 메시지의 의미](#훅-메시지의-의미)
  - [task-router](#task-router)
  - [session-intent-analyzer](#session-intent-analyzer)
  - [병합 대기 사전 확인](#병합-대기-사전-확인)
  - [completion-reminder](#completion-reminder)
- [셸 매트릭스](#셸-매트릭스)
- [CI 명령](#ci-명령)


## 런타임 계약

| 영역 | 계약 | 담당 테스트 |
| --- | --- | --- |
| Python 런타임 | Core·훅·Aside·Antigravity에는 Python 3.11+ 허용(상한 없음, 미래 버전 허용 목록 없음); 문맥 게이트웨이는 `_shared/runtime_resolver.py`를 통해 `compression.zstd`가 동작하는 Python 3.14+ 별도 요구 | `scripts/run_installer_compat_tests.py`, `scripts.tests.test_install_runtime_detection`, `_shared.test_runtime_resolver`, `_shared.test_gateway_exec_spec` |
| Python 부트스트랩 | 기본 설치 절차는 중단하기 전에 패키지 관리자로 Python 설치를 시도합니다. 읽기 전용 정적 진단 명령(`--doctor`, `--status`, `--help`, `--list`)은 `install.sh`와 `install.ps1` 어느 쪽에서도 Python을 자동 설치하지 않습니다 | `scripts.tests.test_install_runtime_detection`, `scripts.tests.test_thin_shells`, `_shared.test_runtime_resolver` |
| Python과 Node 탐색 | `python`, `python3`, `python3.*`, 정상 실행 별칭(예: `pwsh.exe`)과 `Microsoft.DesktopAppInstaller` 스토어 리디렉터를 분리하는 Windows 앱 실행 별칭 5종 분류, Homebrew `Cellar` 및 Windows `WindowsApps` 버전별 경로 고정을 피하는 `stable_launch_path`, Codex→Claude 교차 대체 누출을 제거한 호스트 격리 Node 해석, 공백이 있는 PATH | `scripts.tests.test_install_runtime_detection`, `_shared.test_runtime_resolver`, `_shared.test_runtime_config` |
| 인코딩과 직접 Python | 셸 진입점과 네이티브 래퍼에 UTF-8 모드 강제; 네 호스트의 신규 훅·기록기·게이트웨이 명세는 `/bin/sh -c` 탐색 래퍼 없이 검증된 Python을 `-I -B -X utf8`로 직접 호출하며, Claude·Codex 내부 페이로드는 구조화된 `ghost-alice-hook-invocation.v2` JSON을 사용하고, 3형식 파서가 `legacy_shell_v1`·`legacy_direct_python_v1`·`direct_python_isolated_v2`를 인식하며, Phase A 모듈은 수기 정규식을 사용하지 않습니다 | `scripts.tests.test_install_ps1_encoding`, `scripts.tests.test_install_cmd_wrapper`, `_shared.test_binding_validation`, `_shared.test_hook_definitions`, `_shared.test_hook_definitions_v2`, `_shared.test_direct_python_hooks`, `_shared.test_aside_login`, `_shared.test_gateway_exec_spec` |
| 교차 볼륨 복구, 로그인 루트와 9단계 원장 장벽 | 교차 볼륨 `EXDEV` 시 동일 볼륨 `.ghost-alice-install-rollback`, OS 승인 Aside 로그인 루트(가시 콘솔 창을 유지하는 `FOLDERID_Startup`, `$XDG_CONFIG_HOME/autostart`, `LaunchAgents`), 별도 `.lock` 보존 잠금 파일, 영속 `recovery_state` 체크포인트를 갖춘 게이트웨이+Aside 복합 복구, 9단계 영속 `ledger-migration-barrier.json`, 7조건 은퇴 원장 A 정리 | `_shared.test_migration_barrier_and_recovery`, `_shared.test_aside_srp_and_participant`, `_shared.test_4host_cli_hosts_and_move`, `_shared.test_state_retention` |
| 5대 상태 독립 검증 | 진단은 동등한 네 호스트 모두에 대해 `installed`, `configured`, `runtime_started`, `host_adopted`, `recording_verified`를 독립적으로 보고합니다 | `_shared.test_direct_python_hooks`, `_shared.test_4host_cli_hosts_and_move`, `scripts.tests.test_antigravity_plugin_and_intent` |
| 사용자 홈 경로 | 공백과 ASCII가 아닌 문자를 포함한 HOME 픽스처 지원 유지 | `scripts.tests.test_installer_asset_inventory`, 인스톨러 통합 테스트 |
| PSScriptAnalyzer 선택 사항 | PSScriptAnalyzer는 선택 사항입니다. 모듈이 없으면 파서·정적 테스트가 최소 게이트입니다 | 로컬 전체 검증 |
| 공개 안내 일치 | Claude 명령 래퍼의 대상 경로는 `skill-catalog/skills.json`과 일치해야 합니다. README는 필수 제목과 명령을, index.html은 저장소 루트 기준 링크를 유지해야 합니다 | `scripts/validate_public_surfaces.py`, `scripts/run_installer_compat_tests.py --group public-surface-contract` |
| Ghost-ALICE 새 복제 설치 정책 | `AidALL/ghost-alice`를 새로 복제하고 설치 명령을 실행하면 원격 `refs/heads/main`에서 Core를 내려받습니다. 릴리스 압축을 푼 폴더나 태그를 체크아웃한 폴더에서 `--local-source`를 지정하면 해당 폴더의 파일을 설치합니다. 설치된 관리 명령의 `update`는 원격 `main`을 내려받습니다. | `scripts.tests.test_installer_version_handoff`, `_shared.test_installer_source` |
| v0.5.1에서 업그레이드 | 로컬 `main` 체크아웃을 릴리스 커밋으로 fast-forward한 뒤 그 인스톨러를 실행하면 감지된 두 호스트의 Core를 갱신하고 설치한 커밋을 기록하며, 설치와 무관한 호스트 설정을 보존합니다. | `scripts.tests.test_installer_version_handoff.OfficialReleaseUpgradeTests` |
| Windows 스킬 정션 갱신 및 재시도 | 인스톨러는 스킬 정션을 복사본으로 교체할 때 원본 파일과 다른 호스트가 아직 사용하는 정션을 보존합니다. v0.6.0에서 정션 정리가 실패했다면 현재 인스톨러는 사용이 끝난 정션의 정리를 다시 시도합니다. 사용자가 체크아웃에 보관한 작업 기록의 이동에 동의하면 이동한 원장에서 같은 입력 ID를 조회할 수 있습니다. | `scripts.tests.test_installer_version_handoff.DirectoryLinkUpgradeTests`, `_shared.test_install_transaction_publish.DirectoryLinkCleanupTests` |
| 제공이 끝난 스킬 정리 | 사용자가 스킬 폴더를 이미 삭제했고 진행 중인 이동이 없으면 인스톨러가 해당 호스트의 설치 기록만 정리합니다. 백업 폴더로 옮긴 뒤 중단됐다면 인스톨러가 백업을 확인하고 정리를 이어갑니다. 백업이 달라졌다면 파일을 보존하고 종료 코드 1을 반환합니다. | `scripts.tests.test_installer_default_auto.RetiredSkillUpgradeTests` |
| 설치된 Claude 권한 | 인스톨러는 관리 대상인 오래된 체크아웃 경로의 허용 규칙과 더 이상 설치하지 않는 스킬의 `Skill(<name>)` 권한만 삭제합니다. | `_shared.test_install_hooks.TestInstallHook`, `_shared.test_installed_hook_cleanup` |
| 에이전트 표시 프로필 | 기본값, 허용 값, `--visibility` 옵션과 `--agent-visibility` 별칭은 [에이전트 표시 프로필](../getting-started/installation.md#에이전트-표시-프로필) 절에 있습니다. 네이티브 래퍼의 호환 별칭은 구현 테스트가 계속 검증합니다. 프로필은 생성된 훅 명령 계약을 변경하지 않습니다. | `_shared.test_runtime_config`, `_shared.test_hook_profile_gate`, `_shared.test_install_hooks`, `scripts.tests.test_install_status_contract` |
| 에이전트 표시 런타임 명령 | 플랫폼별 명령은 [플랫폼별 슬래시 명령](../getting-started/installation.md#플랫폼별-슬래시-명령) 절에 있습니다. 문서는 `/visibility`를 Codex 명령으로 안내하면 안 됩니다 | `scripts.tests.test_install_status_contract` |

## 에이전트 훅 런타임 계약

인스톨러는 훅 파일이 있다는 사실만으로 충분하다고 판단하지 않습니다. 인스톨러는 관리 훅 항목과 플랫폼 권한 정책도 현재 저장소 계약과 동기화합니다. 기존 관리 훅 항목의 명령이 인스톨러가 생성하는 명령과 다르면 인스톨러는 그 항목을 교체합니다. `agent_visibility.profile`은 훅 누락·불일치 판정을 완화하지 않습니다.

[책임과 흐름](../../../architecture_ko.md#책임과-흐름)이 작업과 판단의 기록·인증을 Core 코드에 배정합니다. 애드온은 선언한 네이티브 이벤트에 관찰 훅을 등록하며, Core 실행기는 그 훅이 호스트를 막지 못하게 합니다.

실환경 점검은 [실환경 점검 회귀 테스트](live-smoke-regression.md#목적)를 따릅니다. 이 절차는 지원을 주장하는 설치 대상마다 작은 요청 하나를 실행하고 관찰할 신호를 나열합니다.

| 플랫폼 | 런타임 설치 항목 | 계약 | 담당 회귀 테스트 |
| --- | --- | --- | --- |
| Claude Code | `${CLAUDE_CONFIG_DIR:-~/.claude}/CLAUDE.md`, `settings.json` 훅과 `permissions.allow` | `platforms/claude/CLAUDE.md`의 독립적인 관리 블록을 설치하여 임의 작업 디렉터리에서도 공통 계약과 훅 없는 대체 절차를 제공합니다. 관리 표지가 없는 사용자 파일은 변경하지 않고, 설치 상태에 포함하지 않는 제안 파일을 따로 작성합니다. 신규 훅은 검증된 Python을 `-I -B -X utf8`로 직접 호출하고 구조화된 `ghost-alice-hook-invocation.v2` 페이로드와 3단계 소유권 분류(비소유 훅 `iterm2/cc-status` 보존) 및 호스트 격리 Node 해석을 사용합니다. 인스톨러는 설치된 Ghost-ALICE 스킬 전체의 `Skill(<name>)` 허용 규칙을 Claude Code 설정에 기록하며, Core 스킬의 규칙은 설치할 때마다 기록합니다. Core 검사 스킬만 담은 축소된 허용 목록으로는 부족합니다. | `scripts.tests.test_global_rule_blocks`, `scripts.tests.test_validate_entrypoints`, `scripts.tests.test_install_status_contract`, `_shared.test_install_hooks.TestInstallHook`, `_shared.test_direct_python_hooks` |
| Codex | `~/.codex/hooks.json`, `~/.codex/config.toml`, 부트스트랩 `AGENTS.md` | 모델에 노출된 Skill 도구가 없으므로 필수 게이트는 `SKILL.md` 조회와 워크플로 실행으로 기록합니다. 신규 훅은 검증된 Python을 `-I -B -X utf8`로 직접 호출하고 구조화된 v2 페이로드, 원자적 `hooks.json`+`config.toml` 신뢰 보존, 호스트 격리 Node 해석을 사용합니다. 선택적 macOS 문맥 게이트웨이는 버전이 있는 `service_exec_spec`(`v1` 5인수 `-B` 및 `v2` 8인수 `-I -B -X utf8`, Aside 6인수 `-I -B` 거부)을 사용합니다. `hooks.json`의 훅 이벤트 이름은 설치된 설정이며 런타임 호출의 증거가 아닙니다. 게이트 완료 주장은 관찰된 훅 입력·출력 근거, 실환경 점검, 또는 훅 없는 대체 절차나 수동 대체 절차의 문구를 요구합니다. `tool-checkpoint` 훅 항목은 설치·불일치 검증 대상입니다. 주장이 외부 도구 근거를 요구하면 검증 참조에 따라 그 근거를 선택합니다. Windows 네이티브 Codex에서는 별도 실환경 점검이 실제 훅 호출의 입력·출력과 `SKILL.md` 조회 기록을 확인합니다. | `_shared.test_install_hooks`, `_shared.test_direct_python_hooks`, `_shared.test_gateway_exec_spec`, `scripts.check_skill_gate_contract`, Windows 네이티브 실환경 점검 |
| Antigravity | `~/.gemini/config/plugins/ghost-alice/` 전역 1A 플러그인(`plugin.json`, 루트 `hooks.json`, `rules/ghost-alice.md`, `skills/ghost-alice/SKILL.md`), 기존 `~/.gemini/config/` 호환 파일 및 옵션 2 `ghost-alice project` CLI | 기본 설치는 직접 검증 Python `-I -B -X utf8` 훅을 사용하는 전역 1A 플러그인을 등록합니다. 순수 Python 6단계 검증기는 `~/.gemini/config/config.json`을 읽기 전용으로만 조회하며 수정하지 않습니다. `intent.py`는 정규 UUID 호스트 전용 `conversationId`, 제한 재시도, `pending`/`emitted` 영수증 영속화, `USER_CANCELED`/`ERROR` 종결 표지, 잘린 전사나 계속 실행 상태의 `UNRESOLVED` 보존, 전역·프로젝트 훅 간 중복 제거를 보장합니다. | `scripts.tests.test_antigravity_plugin_and_intent`, `scripts.tests.test_global_adapters`, `scripts.tests.test_ag_global`, `scripts.tests.test_project_adapters` |
| Aside | `~/.aside/u/N/AGENTS.md`, 프로필 스킬, OS 승인 로그인 항목 및 옵션 2 `ghost-alice project` CLI | 정규 `ProfileId` 검증, 설치 직후와 OS 승인 로그인(`LaunchAgents` + `Ghost-ALICE Aside N`, `$XDG_CONFIG_HOME/autostart`, 가시 콘솔 창을 유지하는 Windows `FOLDERID_Startup`) 시 직접 `-I -B -X utf8` 로컬 기록기 시작, `AsideWatcherParticipant` 단계적 생명주기와 복합 복구, 가상 홈 소유권 및 쓰기 전 바인딩 검증, SQLite 잠금·불일치 시 커서 보존, 재시작 후 `tasks-page`와 준비된 `new-tab` 턴 연속성을 보장합니다. | `_shared.test_aside_srp_and_participant`, `_shared.test_aside_login`, `scripts.tests.test_global_adapters`, `scripts.tests.test_aside_profile`, `scripts.tests.test_aside_sync` |

Codex의 관리 로더는 설치된 `~/.codex/ghost-alice-governance.md`를 공통 지침 소스로 지정합니다. 작업은 그 소스와 프로젝트 고유 제약을 함께 적용하며, 바로 답할 때는 로더의 도구 없는 답변 규칙을 따릅니다. Status와 doctor는 문단 제목과 관계없이 로더가 지정한 공통 파일을 요구합니다. 인스톨러는 다른 프로젝트의 지침 예산을 늘리지 않습니다. 사용자 거버넌스 파일을 보호하며, Codex 공통 계약 경로가 심볼릭 링크이면 교체를 거부합니다. 자세한 내용은 [공통 거버넌스와 프로젝트 지침](../getting-started/installation.md#공통-거버넌스와-프로젝트-지침)을 확인해 주세요.

## 훅 메시지의 의미

### task-router

입력마다 바로 답할지, 작업으로 task-router를 따를지는 공통 계약의 [Work Selection](https://github.com/AidALL/ghost-alice/blob/main/platforms/common-governance.md#work-selection) 절이 정합니다.

### session-intent-analyzer

인스톨러는 session-intent-analyzer를 호스트의 프롬프트 제출 이벤트(`UserPromptSubmit`)에서 Core 코드의 입력 접수를 담당하는 유일한 훅이자 SessionStart 세션 영수증 훅으로 등록합니다. 호스트는 프롬프트가 제출될 때 프롬프트 제출 이벤트의 훅을 실행하며, 이벤트 이름은 프롬프트를 보낸 주체를 밝히지 않습니다. Core 코드의 입력 접수가 호스트가 `user` 역할로 전달한 프롬프트를 기록하는 방식은 세션 게이트 매트릭스의 [세션 의도 원장 계약](session-gate-matrix.md#세션-의도-원장-계약)이 정합니다.

### 병합 대기 사전 확인

SessionStart 훅의 병합 대기 알림이 뜻하는 것과, 응답 모델이 매니페스트를 확인하고 그 항목을 검토하는 시점은 [merge-companion](https://github.com/AidALL/ghost-alice/blob/main/merge-companion/SKILL.md#entry-and-activation)이 정합니다.

### completion-reminder

Core 코드의 Stop 스크립트는 [훅 호출](../../../architecture_ko.md#훅-호출)이, 제출 전 확인은 [근거와 네이티브 표시](../../../architecture_ko.md#근거와-네이티브-표시)가 설명합니다. 제출 후 누가 어떤 판정을 기록하는지는 [답변 검토 안내](../reference/reply-review.md)를 참고하세요.

훅 실행기는 실행하는 모든 훅의 JSON 출력에서 차단·정지·권한 결정 제어를 제거하고 차단·정지·거부·사용자 확인 요청을 `systemMessage`로 알리며, 훅의 종료 코드 2를 차단하지 않는 종료 코드 1로 변환합니다. 훅 로그는 원래 종료 코드를 보존합니다. [Verification-before-completion](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/SKILL.md)은 주장 범위와 완료 확인 블록의 형식을 정합니다. [검토 참조](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/references/response-review.md)는 기록 복구와 전달을, [출력 의미](tool-output-semantics.md#검토출력계속-작업)는 반환 상태를 정의합니다. 인스톨러 테스트는 등록된 훅 항목과 플랫폼 연결을 확인할 뿐 모델 판단이 참인지 검증하지 않습니다.

## 셸 매트릭스

| 환경 | 필수 검증 범위 | 자동화 |
| --- | --- | --- |
| macOS bash 3.2 | `install.sh` 구문 분석과 대상을 지정한 install/status 실행 | 로컬 macOS 전체 검증 |
| 최신 bash | Linux/GitHub Actions의 `install.sh` 점검과 unittest 통합 테스트 | `ci.yml`의 `Public validation` 작업 |
| zsh 호출 | `zsh install.sh`는 bash 전용 문법을 실행하기 전에 bash로 자신을 다시 실행하고, 그다음 Python 인스톨러 `_shared/installer/cli.py`를 실행합니다 | `scripts.tests.test_installer_compat_matrix` |
| Linux bash | `install.sh --platform codex --skip-source-health task-router` 픽스처 | `scripts.tests.test_install_preflight_quarantine` |
| WSL | Linux bash와 동일하며 Windows 경로 경계 점검 포함 | 수동 또는 Windows CI |
| Git Bash | `copy-fallback` 설치 방식, `~/.codex/hooks.json`을 통한 Codex 훅 설정, UTF-8 로케일과 Python UTF-8 모드 강제 | 런타임 감지와 Codex 훅 설정 테스트 |
| Windows 갱신 명령 | 갱신 중에 `ghost-alice.cmd`가 교체돼도 실행 중인 명령은 PowerShell이 반환한 종료 코드를 호출자에게 전달합니다. 교체된 파일의 줄바꿈 형식이 달라도 PowerShell을 다시 실행하지 않습니다. | `scripts.tests.test_thin_shells.ThinInstallCmdTests` |
| Windows·macOS·Linux 데스크톱 앱 종료 | 자원 기반 종료 범위가 변경 대상·미완료 저널·원장 이동 의존 자원과 동등한 네 호스트(Claude Code, macOS 보조 번들 및 `Spot.app` 심볼릭 링크를 포함한 Codex, Antigravity, Aside)의 2단계 검증 프로세스 교집합을 산출합니다. 무관한 앱과 미확인 `unknown` 보조 프로세스는 종료하지 않습니다. 동의를 받은 뒤 정상 종료를 먼저 요청하고 남은 검증 인스턴스만 별도 동의로 강제 종료합니다. 새로 실행한 앱에는 이전 동의를 적용하지 않으며, 대화형 설치에서는 종료 요청 전 등록된 설치 출처를 다시 확인합니다. | `_shared.test_4host_cli_hosts_and_move`, `_shared.test_installer_hosts_preservation_diagnostics.WriterObservationTests`, `_shared.test_installer_hosts_preservation_diagnostics.WriterTerminationTests`, `_shared.test_installer_cli.CandidateHandoffTests` |
| Windows의 Codex 훅 신뢰 설정 | 인스톨러는 `hooks.state`에 `hooks.json`의 Windows 경로를 사용합니다. 업데이트 시 기존 키를 옮기고 훅의 비활성화 설정과 사용자의 신뢰 결정을 유지합니다. 훅 순서 변경, 원장 이동, 제거도 시험합니다. | `_shared.test_install_hooks.TestCodexUnixHookConfig`, `_shared.test_installed_hook_cleanup.InstalledHookCleanupTests`, `_shared.test_codex_hook_removal_trust`, `_shared.test_install_destination` |
| Windows 네이티브 Codex 훅 점검 | 네이티브 Windows Codex 인스톨러 명령 `.\install.cmd --platform codex`가 Codex 부트스트랩, `hooks.json`, 훅을 활성화한 `config.toml`을 작성하고, 실환경 점검이 훅 호출의 입력·출력을 관찰합니다 | `scripts.tests.test_install_status_contract`, `docs/ko/policies/live-smoke-regression.md` |
| Windows 표시 설정 점검 | 네이티브 래퍼가 표시 설정 인수를 `_shared/install_hooks.py --visibility`까지 전달합니다. 호환용 표시 설정 별칭도 계속 허용하며, status는 훅 상태와 런타임 프로필을 따로 출력합니다 | `scripts.tests.test_install_status_contract`, Windows PowerShell/CMD 실환경 점검 |
| Windows PowerShell 5.1 | 지원하지 않습니다. `install.ps1`은 UTF-8 BOM과 Windows PowerShell 5.1 문법(`PSUseCompatibleSyntax`, 대상 5.1)을 유지해 5.1에서도 첫 문장까지 실행됩니다. 그 문장이 `PowerShell 7.6 or newer is required`와 `winget install --id Microsoft.PowerShell --exact`를 출력하고 종료 코드 1로 끝냅니다 | `scripts.tests.test_thin_shells`, `scripts.tests.test_install_ps1_encoding`, `scripts.tests.test_powershell_static_analysis` |
| PowerShell 7 | 기준선은 7.6 LTS 계열입니다. `install.ps1`은 PowerShell 7.6 이상에서 실행되고, 더 낮은 7.x는 같은 요구 문구로 멈춥니다. 인스톨러는 PowerShell을 설치하지 않습니다. 콘솔 입출력을 UTF-8로 설정하고 Python 실행 전 Windows Store Python 별칭을 사전 분류하며, 변경 명령에서만 Python 3.11 이상을 자동 준비하고(`--doctor`, `--status`, `--help`, `--list`에서는 자동 설치 생략), 예전 PowerShell 매개변수 이름을 cli 플래그로 바꾸어 모든 인수를 순서대로 `_shared/installer/cli.py`에 넘기고 그 종료 코드를 돌려줍니다 | `scripts.tests.test_thin_shells`(CI 러너처럼 `pwsh`가 있으면 `install.ps1`을 실행), `scripts.tests.test_powershell_static_analysis`, `_shared.test_runtime_resolver` |
| CMD 래퍼 | `pwsh.exe`로 `install.ps1`을 실행합니다. `pwsh.exe`가 없으면 `powershell.exe`로 요구 버전 문구를 출력합니다. 래퍼가 UTF-8을 설정하고 CMD가 해석한 인수를 전달한 뒤 PowerShell의 종료 코드를 반환합니다. 호출 셸이 인스톨러 시작 전에 환경 변수를 확장하거나 인용부호를 바꾸거나 긴 경로의 배치 파일을 열지 못할 수 있습니다. 옵션과 도움말은 Python 인스톨러가 제공합니다. | `scripts.tests.test_install_cmd_wrapper`, `scripts.tests.test_thin_shells` |

## CI 명령

플랫폼 공통 최소 Python 게이트:

```bash
python3 -m pip install pytest
python3 scripts/run_installer_compat_tests.py
```

`shared-all` 그룹은 `_shared/`에서 unittest 자동 탐색으로 찾은 테스트와 `_shared/test_install_destination.py`의 pytest 함수를 실행합니다. 두 실행 중 하나라도 실패하면 그룹이 실패합니다.

`scripts/run_installer_compat_tests.py`를 `--group` 없이 실행하면, 이 스크립트는 `within` 필드에 다른 그룹을 지정한 개별 그룹을 건너뜁니다. `within`에 지정된 그룹이 그 개별 그룹의 테스트 모듈을 모두 실행하므로, 각 테스트 모듈은 한 번만 실행됩니다. 개별 그룹은 `--group`으로 이름을 지정해 따로 실행합니다.

개별 그룹:

```bash
python3 scripts/run_installer_compat_tests.py --list
python3 scripts/run_installer_compat_tests.py --group installer-runtime-detection
python3 scripts/run_installer_compat_tests.py --group public-surface-contract
python3 scripts/run_installer_compat_tests.py --group installer-status-contract
python3 scripts/run_installer_compat_tests.py --group installer-powershell-static
```

선택 사항인 분석기 검사는 위 `installer-powershell-static` 그룹이 제공합니다. 분석기 직접 호출은 의도적으로 공개 설치 안내에 포함하지 않습니다.

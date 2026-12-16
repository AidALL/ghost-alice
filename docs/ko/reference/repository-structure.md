# 저장소 구조

[🇺🇸 English](../../reference/repository-structure.md) | [🇰🇷 한국어](./repository-structure.md)

[문서 목록](../README.md)

이 문서는 저장소 지도입니다.
## 목차

- [최상위 문서](#최상위-문서)
- [인스톨러와 플랫폼](#인스톨러와-플랫폼)
- [공용 모듈](#공용-모듈)
- [Core 거버넌스와 런타임 게이트](#core-거버넌스와-런타임-게이트)
- [공식 문서와 정책](#공식-문서와-정책)
- [설치된 런타임 상태](#설치된-런타임-상태)
- [런타임 상태 보존](#런타임-상태-보존)


## 최상위 문서

| 경로 | 역할 |
| --- | --- |
| [README.md](../../../README.md) | 간결한 공개 진입점 |
| [README_ko.md](../../../README_ko.md) | README.md와 짝을 이루는 한국어 공개 진입점 |
| [architecture.md](../../../architecture.md), [architecture_ko.md](../../../architecture_ko.md) | 양 언어 Core 책임·데이터 흐름 안내 |
| [AGENTS.md](https://github.com/AidALL/ghost-alice/blob/main/AGENTS.md) | 현재 호스트 계약의 프로젝트 로더 |
| [공통 거버넌스](https://github.com/AidALL/ghost-alice/blob/main/platforms/common-governance.md) | 호스트별 규칙과 결합하는 공통 계약 원본 |
| [CLAUDE.md](https://github.com/AidALL/ghost-alice/blob/main/CLAUDE.md) | Claude Code 프로젝트 규칙의 진입점 |
| [index.html](../../../index.html), [index_ko.html](../../../index_ko.html) | GitHub Pages 영어·한국어 홈페이지 |
| [답변 제출과 사후 검토](./reply-review.md) | 입력과 작업 선택, 답변 본문과 판정을 연결하는 절차 |

## 인스톨러와 플랫폼

| 경로 | 역할 |
| --- | --- |
| [install.sh](https://github.com/AidALL/ghost-alice/blob/main/install.sh) | macOS·Linux·WSL·Git Bash 설치 진입점 |
| [install.ps1](https://github.com/AidALL/ghost-alice/blob/main/install.ps1) | PowerShell 7.6 이상용 Windows 설치 진입점 |
| [install.cmd](https://github.com/AidALL/ghost-alice/blob/main/install.cmd) | Windows CMD에서 인수를 전달하는 실행 파일 |
| [platforms/codex/](https://github.com/AidALL/ghost-alice/tree/main/platforms/codex) | Codex 부트스트랩의 원본 |
| [hooks/](https://github.com/AidALL/ghost-alice/tree/main/hooks) | 인스톨러가 `~/.ghost-alice/git-hooks/`에 작성하는 `post-merge` 스크립트의 원본 |

인스톨러 전체 구조는 [인스톨러 아키텍처](./installer-architecture.md)를 확인해 주세요.

## 공용 모듈

| 경로 | 역할 |
| --- | --- |
| [_shared/](https://github.com/AidALL/ghost-alice/tree/main/_shared) | 인스톨러와 스킬이 공유하는 도우미 |
| [_shared/secrets/](https://github.com/AidALL/ghost-alice/tree/main/_shared/secrets) | 외부 자격 증명을 조회하는 도우미 |
| [_shared/mcp/](https://github.com/AidALL/ghost-alice/tree/main/_shared/mcp) | MCP 설치 도우미 |
| [scripts/](https://github.com/AidALL/ghost-alice/tree/main/scripts) | 카탈로그 생성·검증·인스톨러 호환성·공개 안내 검증 스크립트 |

## Core 거버넌스와 런타임 게이트

| 경로 | 역할 |
| --- | --- |
| [session-intent-analyzer/](https://github.com/AidALL/ghost-alice/tree/main/session-intent-analyzer) | 응답 모델이 자신의 입력 해석과 목적·범위·제약·결정·질문·완료 조건을 의도 원장에 기록하는 절차입니다. 항목마다 응답 모델이 기록한 출처 표지로 출처를 밝히며, 출처 표지가 없는 항목은 출처가 기록되지 않습니다 |
| [task-router/](https://github.com/AidALL/ghost-alice/tree/main/task-router) | 응답 모델이 자신의 정확한 입력 해석을 조회하고 현재 작업과 스킬을 선택하는 Core 절차입니다 |
| [boundary-contract/](https://github.com/AidALL/ghost-alice/tree/main/boundary-contract) | 응답 모델이 작업 범위 선언을 작성하는 절차입니다. 인간 사용자의 지시가 정한 목적, 그 지시가 허가한 작업 안에서 응답 모델이 선언한 허용 대상과 행동·단계·자원 한도, 인간 사용자가 금지했거나 프로젝트 지침이 금지했거나 응답 모델이 스스로 정한 더 좁은 한도로 제외한 금지 대상과 행동, 완료 조건·중지 조건을 기록합니다 |
| [coding-convention/](https://github.com/AidALL/ghost-alice/tree/main/coding-convention) | 개발 작업 절차를 제공하는 스킬 모음 |
| [skill-catalog/](https://github.com/AidALL/ghost-alice/tree/main/skill-catalog) | 각 `SKILL.md` 머리말에서 생성한 스킬 카탈로그 `skills.json`과 그 스키마 `schema.json`, 애드온 매니페스트 스키마 `addon-schema.json` |
| [_shared/stop_notice.py](https://github.com/AidALL/ghost-alice/blob/main/_shared/stop_notice.py) | Stop 처리기는 호출마다 `observation_id`를 부여하고 전달받은 답변을 한 번 추출해 대조 함수와 원장 기록 함수를 각각 호출합니다. 훅 실행기는 처리 결과인 `stop_notice`와 호스트용 출력을 같은 로그 행에 기록합니다. |
| [_shared/native_completion.py](https://github.com/AidALL/ghost-alice/blob/main/_shared/native_completion.py) | `assess_stop`은 입력과 작업 선택을 읽고 보고 형식을 확인합니다. 확인한 문제와 선언된 후속 작업을 반환합니다. |
| [session-intent-analyzer/scripts/session_intent_ledger.py](https://github.com/AidALL/ghost-alice/blob/main/session-intent-analyzer/scripts/session_intent_ledger.py) | 원장 기록 함수는 호출별로 답변과 확인된 연결을 보관합니다. 조회 함수는 해당 호스트와 세션에서 `reply_key`로 답변을 찾습니다. |
| [_shared/completion_assessment.py](https://github.com/AidALL/ghost-alice/blob/main/_shared/completion_assessment.py) | Core는 지정한 답변과 그 검토 기록을 조회합니다. 주장별 참조를 준비하고 검토 모델의 판정을 그 답변과 당시 작업 선택에 연결합니다. |

## 공식 문서와 정책

| 경로 | 역할 |
| --- | --- |
| [official-docs/derived/](https://github.com/AidALL/ghost-alice/tree/main/official-docs/derived) | 공개 기여자가 따라야 하는 준수 절차이며 장문 철학은 위키에서 제공합니다 |
| [docs/policies/](https://github.com/AidALL/ghost-alice/tree/main/docs/policies) | 영어 실행 환경·플랫폼·평가 정책 문서 |
| [docs/ko/policies/](https://github.com/AidALL/ghost-alice/tree/main/docs/ko/policies) | 정책 문서의 한국어 대응 자료 |

## 설치된 런타임 상태

다음 경로는 저장소 밖의 사용자 홈 디렉터리 아래에 있습니다.

| 경로 | 역할 |
| --- | --- |
| `~/.ghost-alice/install-state/` | 인스톨러가 기록한 플랫폼별 설치 상태 |
| `~/.ghost-alice/pending-merges/` | 인스톨러가 백업한 외부 변경의 병합 대기 자료입니다. 외부 변경은 설치 뒤 인스톨러가 설치본에서 찾은, 인스톨러의 기록에 없는 변경이며, 변경한 주체를 인스톨러가 기록하지 않습니다 |
| `~/.ghost-alice/uninstall-reports/` | 제거 명령이 작성한 결과 |
| `~/.ghost-alice/secrets.env` | 표준 자격 증명 도우미의 저장소 |
| `~/.agents/skills/` | Codex용 사용자 스킬 복사 설치 위치 |
| `~/.claude/skills/` | Claude Code용 스킬 설치 위치 |

플랫폼 설치본은 모든 프로젝트에 공통 거버넌스를 제공합니다. Codex의 관리 로더는 `~/.codex/ghost-alice-governance.md`를 지정하며, Claude의 관리되는 전역 `CLAUDE.md`는 공통 계약을 담습니다. 프로젝트 지침 파일은 프로젝트 고유 제약을 제공합니다. [설치 안내](../getting-started/installation.md#공통-거버넌스와-프로젝트-지침)는 소스·설치본·응답 모델 사이의 전달을 설명합니다.

## 런타임 상태 보존

`_shared/state_retention.py`는 Core 설치가 `~/.ghost-alice`와 호스트 폴더 아래에 작성하는 파일·폴더와 각 항목의 보존 규칙을 기록합니다. 로그 작성자는 작성 시점에 크기·개수 제한을 적용하며, 여러 프로세스가 덧붙일 때는 로그 잠금 하나 아래에서 추가와 회전을 수행합니다. 일반 로그 유지 작업이 실패하면 `~/.ghost-alice/state-retention-failures.jsonl`에 한 줄을 기록하고 작성자는 계속 실행합니다. 이 파일은 마지막 500줄을 남기며 `--doctor`가 보고합니다. 로그 잠금을 2초 넘게 기다리면 보존 규칙을 적용하지 않고 줄을 덧붙인 뒤 기다린 사실을 기록합니다. 끝까지 쓰지 못한 로그 줄의 실패도 가능하면 기록합니다. Windows와 `flock`을 거부하는 파일 시스템에서는 기존 잠금 없는 동작을 유지합니다. 스테이징 폴더 삭제 실패도 같은 진단 파일에 기록합니다. 필수 폐기·이전 사본 정리는 [담당 절차](installer-architecture.md#폐기와-최종-정리)에 따라 미완료를 호출자에게 전달합니다. 보존 표의 `retired-assets` 항목은 명명 전용 방식 `owner-completed`를 사용하며, `state_retention.apply()`가 해당 사본을 삭제하지 않습니다. 테스트는 생성된 경로에 표 항목이 있는지, 자동 삭제 규칙을 적용하는 작성자가 있는지 확인합니다.

| 경로 | 규칙 | 적용 주체 |
| --- | --- | --- |
| `~/.ghost-alice/session-logs/<host>/<session>/` | 모든 호스트 폴더에서 훅 로그가 14일 넘게 갱신되지 않은 세션 폴더를 오래된 순으로 한 번에 50개까지 삭제 | 새 세션의 첫 훅 로그 행 |
| `~/.ghost-alice/io-trace.jsonl` | 10,000줄을 넘으면 마지막 5,000줄만 남김 | io-trace 행마다 |
| `~/.ghost-alice/install/` | 보관한 코드 패키지별 최신 성공 실행 한 건과 실패·중단·결과 미확인 실행의 최근 30회 기본 상한. 실행마다 로그와 이벤트 기록을 한 쌍으로 보관하며, 종료 정리에서 현재 쌍을 보호하므로 후자 묶음은 일시적으로 31회가 남을 수 있습니다. | 인스톨러, 새 로그를 열기 전과 최종 결과를 기록한 뒤 |
| `~/.ghost-alice/install-state/<host>-events.jsonl` | 5MB를 넘으면 이전 파일 하나로 이동 | 게시 실패나, 더 이상 설치하지 않는 스킬·명령을 백업으로 옮길 때마다 |
| `~/.ghost-alice/rollbacks/` | `owner-completed`: 현재 의존이 없는 변경 없는 관리 원본을 삭제하며 미완료 복구와 외부 변경을 보존 | 전체 또는 일부 Core 설치 성공 뒤 [완료된 게시 정리](installer-architecture.md#설치에-성공한-코드-버전) |
| `~/.ghost-alice/versions/` | 현재 버전을 포함한 성공 코드 버전 총 3개. 실제 사용 중이거나 수정되어 추가로 보존한 버전은 경로와 이유를 표시 | 완료된 게시 정리 뒤 [성공 소스 보관 담당자](installer-architecture.md#설치에-성공한-코드-버전) |
| `~/.ghost-alice/deprecated-skill-backups/`, `~/.claude/retired-command-backups/` | `owner-completed`: 담당자가 완료 근거로 복구·검토 필요가 해소된 사본을 삭제하고, 미완료·수정·미확인 사본은 보존 | [최종 정리 담당자](installer-architecture.md#폐기와-최종-정리) |
| `~/.ghost-alice/uninstall-reports/` | 최근 보고서 30개 | 제거 명령, 새 보고서를 작성하기 전 |
| `~/.ghost-alice/context-gateway/usage.jsonl` | 20MB를 넘으면 이전 파일 하나로 이동 | 게이트웨이 이벤트마다 |
| `~/.ghost-alice/context-gateway/service.log` | 5MB를 넘으면 `service.log.1`로 복사한 뒤 비움. launchd가 서비스를 위해 이 파일을 열어 두기 때문 | 게이트웨이, 시작할 때 |
| `~/.ghost-alice/context-gateway/backups/` | 최근 등록 5개와 설치 기록이 가리키는 백업 | 게이트웨이 등록이 성공할 때마다 |
| 호스트 폴더의 `settings.json.bak*`, `hooks.json.bak*` | 최근 3개 | 훅 설정을 작성할 때마다 |

한도를 크게 넘은 파일은 최근 부분만 한도만큼 지난 파일로 남깁니다. 게이트웨이는 요청 필드를 항목 수, 바이트 합, 종류·역할별 개수로 기록하고, 사용량 이벤트마다 사용량 값을 하나만 기록합니다. `response-end`에는 응답이 끝난 방식을 `completed`, `client-closed`, `upstream-closed` 중 하나로 기록합니다. 클라이언트가 연결을 닫으면 `service.log`에 traceback 대신 이 결과가 남습니다. 설치 기록, Git 훅 파일, 호스트 설정, 설치된 스킬과 런타임은 같은 경로의 파일을 교체합니다. 보존 프로그램은 외부 변경이 들어 있을 수 있는 `~/.ghost-alice/uninstall-backup/<host>/support-state/` 아래의 제거 보존 사본과 병합 대기 사본을 보존합니다. 폐기 사본은 위의 `owner-completed` 규칙을 따릅니다. Core 원장은 세션 영수증이 지정한 루트를 사용합니다. 새 설치의 기본값은 `~/.ghost-alice/session-intent/`이며 기존 명시적 루트는 이관 전까지 유지합니다. 보존 담당자는 기본 원장 하위 자료를 `user-kept`로 분류하며 원장 행과 원문 근거를 삭제하지 않습니다.

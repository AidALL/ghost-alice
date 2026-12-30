# Ghost-ALICE OS

[🇺🇸 English](./README.md) | [🇰🇷 한국어](./README_ko.md)

Ghost-ALICE는 Claude Code, Codex, Antigravity, Aside에서 AI가 요청을 어떻게 처리했는지 확인하도록 돕습니다. 앱이 전달한 입력과 답변, 파일 경로와 실행 명령을 살펴보고 AI가 어디까지 검증했는지 확인할 수 있습니다.

[웹사이트](https://aidall.github.io/ghost-alice/index_ko.html) · [사용 안내](./docs/ko/README.md) · [로드맵](https://aidall.github.io/ghost-alice/roadmap_ko.html) · [아키텍처](./architecture_ko.md)

## 빠른 시작

Ghost-ALICE는 앱이 전달한 사용자 입력 원문과 답변 본문을 이 컴퓨터에 저장합니다. [Ghost-ALICE를 제거해도](./docs/ko/getting-started/uninstall.md) 저장된 입력과 답변은 남습니다.

작업을 저장하세요. [설치 페이지](https://aidall.github.io/ghost-alice/index_ko.html#get-started)에서 내 운영체제의 복사 버튼을 누르세요. Windows에서는 PowerShell, macOS와 Linux에서는 터미널에 붙여넣고 Enter를 누르세요. 같은 명령으로 업데이트할 수 있습니다.

[Git](https://git-scm.com/downloads)을 먼저 설치하세요. Windows에서는 [PowerShell 7.6 이상](https://learn.microsoft.com/ko-kr/powershell/scripting/install/installing-powershell-on-windows)도 필요합니다.

### Windows · PowerShell

```text
if (Test-Path "$HOME/.ghost-alice/bin/ghost-alice.cmd" -PathType Leaf) { & "$HOME/.ghost-alice/bin/ghost-alice.cmd" update } else { git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice"; if ($?) { & "$HOME/ghost-alice/install.cmd" } }
```

### Linux · macOS · WSL — 터미널

```bash
if [ -x "$HOME/.ghost-alice/bin/ghost-alice" ]; then "$HOME/.ghost-alice/bin/ghost-alice" update; else git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice" && bash "$HOME/ghost-alice/install.sh"; fi
```

기본 설치 한 번으로 Claude Code, Codex, Antigravity, Aside 중 설정 폴더가 있는 모든 앱에 `main`의 Core 0.9.2를 설치합니다. 나중에 만든 프로젝트에도 바로 적용됩니다. 처음 쓰는 앱이라면 설치 전에 한 번 열어 설정 폴더를 만들어 주세요.

종료 방식과 앱 목록을 확인하고 동의할 때만 `y`를 입력하세요. Windows에서는 기본 창이 없는 프로세스에 정상 종료를 요청하지 않습니다. 강제 종료는 별도 동의가 필요하며 저장하지 않은 작업은 사라질 수 있습니다. 설치가 끝나면 앱을 다시 여세요.

[설치가 멈췄을 때](./docs/ko/getting-started/installation.md#설치가-멈췄을-때) · [운영체제별 설치 안내](./docs/ko/getting-started/installation.md)

## 설치할 버전 선택

| 설치 대상 | 설치 방법 |
| --- | --- |
| `main` · Core 0.9.2 | [빠른 시작](#빠른-시작)의 명령을 실행하세요. 설치 후 `update` 명령도 `main`을 따릅니다. |
| [공개 릴리스 v0.9.2](https://github.com/AidALL/ghost-alice/releases/tag/v0.9.2) | 릴리스 압축 파일을 풀고 [해당 폴더에서 설치하는 방법](./docs/ko/getting-started/installation.md#저장소-폴더나-릴리스-압축-파일에서-설치하기)을 따르세요. |

## 앱별 기록 방식

| 앱 | Ghost-ALICE가 요청과 답변을 확인하는 방법 |
| --- | --- |
| Claude Code | 입력 훅이 요청을 기록합니다. 직접 답변은 대화 기록의 상위 메시지와 대조합니다. |
| Codex | 초기화된 원장에 입력이 없어도 전달받은 답변을 보존합니다. 위임 요청은 대화 기록에서 근거를 확인한 경우에만 연결합니다. |
| Antigravity | 플러그인이 앱에서 지정한 대화 기록의 사용자 단계와 요청을 대조합니다. 같은 단계에서 다시 호출되면 기존 입력 ID를 사용합니다. |
| Aside | 프로필별 기록기가 Tasks의 새 대화를 읽기 전용으로 확인합니다. 비공개 작업과 임시 작업은 제외합니다. |

[상태 확인 안내](./docs/ko/getting-started/installation.md#상태-확인)에서 설치 여부를 확인하세요. 실제 기록 여부는 해당 세션의 로컬 기록에서 따로 확인해야 합니다. 한 폴더에서만 Antigravity나 Aside를 연동하려면 [프로젝트 어댑터 안내](./docs/ko/reference/project-adapters.md)를 참고하세요.

## 요청을 처리하는 과정

<img src="imgs/Ghost-ALICE_logo.png" alt="Ghost-ALICE OS 로고" width="160">

도구가 필요한 작업에서 응답 모델은 요청을 새로 해석하거나 해석을 바꾸면 자신이 이해한 목표와 제약을 보여 줍니다. 사용자는 작업 중에도 해석을 바로잡을 수 있습니다. 모델은 허용된 작업을 진행하고, 사용자가 정정하면 그 지시와 충돌하는 작업을 멈춥니다.

모델은 주장마다 원본 근거를 확인하고 답변 전체가 목적과 제약에 맞는지 판단한 뒤 호스트에 한 번 제출합니다. 호스트는 답변을 표시합니다. Core는 어댑터가 전달을 확인한 답변을 원장에 저장합니다. 사후 검토가 필요하면 권한을 받은 검토 모델이 [저장된 답변을 조회해 판정합니다](./docs/ko/reference/reply-review.md).

단독 흐름은 [Core 아키텍처](./architecture_ko.md), 상세 계약은 [세션 게이트 매트릭스](./docs/ko/policies/session-gate-matrix.md)를 참고해 주세요.

## 애드온

Core 저장소 폴더에서 아래 명령을 실행하세요. `/path/to/addon-repo`를 애드온 폴더 경로나 저장소 URL로 바꿔 주세요.

```bash
bash install.sh --addon-source /path/to/addon-repo
```

운영체제별 명령, 사용자 정의 애드온 소스, 플랫폼 선택과 제거는 [설치 안내](./docs/ko/getting-started/installation.md)와 [애드온 참조](./docs/ko/reference/addons.md)를 확인해 주세요.

## 문서 안내

[문서 목록](./docs/ko/README.md)은 영어·한국어 대응 문서를 모두 연결합니다. [GitHub 위키](https://github.com/AidALL/ghost-alice/wiki/홈)는 설계 원칙과 아키텍처를 설명하고, 위키의 [애드온 작성](https://github.com/AidALL/ghost-alice/wiki/애드온-작성) 페이지는 애드온을 작성하는 방법을 설명합니다.

## 프로젝트가 지키는 기준

- Ghost-ALICE OS는 에이전트 세션의 작업을 관리하는 운영 계층이며, 범용 운영체제는 아닙니다.
- 응답 모델의 입력 해석, 작업 범위, 검증 기준, 설치 상태를 핵심 관리 대상으로 다룹니다.
- 인스톨러는 자신이 관리하는 파일과 설정을 추적하며, 관리 대상임을 입증할 수 없으면 삭제 범위를 넓히지 않습니다.

[에이전트 표시 프로필](./docs/ko/getting-started/installation.md#에이전트-표시-프로필)은 사용자에게 보이는 거버넌스 메시지의 양을 정합니다. 기본값과 플랫폼별 명령은 설치 안내에 있습니다.

Core가 입력을 기록하는 시점과 `--doctor`가 보고하는 오류는 [입력 기록과 진단](docs/ko/getting-started/troubleshooting.md#입력-기록과-진단)을 참고하세요.

전체 제거가 필요하시면 다음 명령을 사용해 주세요.

```bash
bash install.sh --uninstall
```

```cmd
.\install.cmd --uninstall
```

## 기여와 검증

스킬, 인스톨러 동작, 공개 명령을 변경하기 전에는 [AGENTS.md](https://github.com/AidALL/ghost-alice/blob/main/AGENTS.md)를 읽어 주세요. 스킬을 추가하거나 수정할 때는 기여 안내의 [Skill Changes](https://github.com/AidALL/ghost-alice/blob/main/CONTRIBUTING.md#skill-changes) 단계를 따라 주세요.

공개 문서와 명령 안내의 일관성은 다음 명령으로 검증하실 수 있습니다.

```bash
python3 scripts/validate_public_surfaces.py
```

세션 검사 규칙 검증 명령은 사용자용 정책 안내를 확인합니다.

```bash
python scripts/check_skill_gate_contract.py
```

인스톨러 호환성 검사 그룹과 그 명령은 인스톨러 플랫폼 호환성 매트릭스의 [CI 명령](./docs/ko/policies/installer-platform-compatibility-matrix.md#ci-명령) 절에 있습니다.

## 라이선스

Ghost-ALICE OS 프로젝트가 소유한 소스 코드와 문서는 Apache License, Version 2.0으로 제공됩니다. 자세한 내용은 [LICENSE](./LICENSE), [NOTICE](./NOTICE), [THIRD_PARTY_NOTICES.md](https://github.com/AidALL/ghost-alice/blob/main/THIRD_PARTY_NOTICES.md)를 확인해 주세요.

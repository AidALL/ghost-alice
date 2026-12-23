# Ghost-ALICE OS

[🇺🇸 English](./README.md) | [🇰🇷 한국어](./README_ko.md)

Ghost-ALICE는 Claude Code와 Codex가 어떤 명령을 실행했고 어떤 파일을 사용했는지 확인할 수 있게 해 줍니다.

## 빠른 시작

Ghost-ALICE는 앱이 전달한 사용자 입력 원문과 답변 본문을 이 컴퓨터에 저장합니다. [Ghost-ALICE를 제거해도](./docs/ko/getting-started/uninstall.md) 저장된 입력과 답변은 남습니다.

작업을 저장하고 PowerShell이나 터미널을 별도로 여세요. 내 운영체제의 명령을 복사해 붙여넣고 Enter를 누르세요. 어느 폴더에서 시작해도 됩니다.

[Git](https://git-scm.com/downloads)을 먼저 설치하세요. Windows에서는 [PowerShell 7.6 이상](https://learn.microsoft.com/ko-kr/powershell/scripting/install/installing-powershell-on-windows)도 필요합니다.

### Windows · PowerShell

```text
if (Test-Path "$HOME/.ghost-alice/bin/ghost-alice.cmd" -PathType Leaf) { & "$HOME/.ghost-alice/bin/ghost-alice.cmd" update --ref refs/heads/main } else { git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice"; if ($?) { & "$HOME/ghost-alice/install.cmd" } }
```

### Linux · macOS · WSL — 터미널

```bash
if [ -x "$HOME/.ghost-alice/bin/ghost-alice" ]; then "$HOME/.ghost-alice/bin/ghost-alice" update --ref refs/heads/main; else git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice" && bash "$HOME/ghost-alice/install.sh"; fi
```

인스톨러는 `main`에서 최신 파일을 받아 Claude Code와 Codex 중 설치된 앱에 Ghost-ALICE를 설치합니다. 이미 설치했다면 각 앱에서 선택한 Core 스킬 중 지금도 제공하는 스킬을 갱신합니다.

앱 종료 질문이 나오면 목록을 확인하고 정상 종료에 동의할 때만 `y`와 Enter를 누르세요. 앱이 계속 실행 중이면 인스톨러가 강제 종료할지 따로 묻습니다. 저장하지 않은 작업은 사라질 수 있습니다. 설치가 끝나면 앱을 다시 여세요.

[설치가 멈췄을 때](./docs/ko/getting-started/installation.md#설치가-멈췄을-때) · [운영체제별 설치 안내](./docs/ko/getting-started/installation.md)

Aside와 Antigravity는 [프로젝트 어댑터 안내](./docs/ko/reference/project-adapters.md)를 참고하세요. 소스에서 별도 명령을 실행하면 지정한 프로젝트에 지침과 스킬을 설치합니다. Aside에서는 선택한 작업이나 프로젝트의 새 작업에서 입력과 응답을 동기화할 수 있습니다. Antigravity에서는 이벤트 관찰과 검증된 사용자 입력·최종 답변 기록을 각각 켤 수 있습니다.

## 공개 릴리스 0.8.0

[v0.8.0 릴리스](https://github.com/AidALL/ghost-alice/releases/tag/v0.8.0) · [웹사이트](https://aidall.github.io/ghost-alice/index_ko.html) · [릴리스 아키텍처](https://github.com/AidALL/ghost-alice/blob/v0.8.0/architecture_ko.md)

`main` 최신판을 설치하거나 기존 설치본을 갱신하려면 [빠른 시작](#빠른-시작)에서 운영체제에 맞는 명령을 복사해 그대로 실행하세요. 로컬 저장소를 따로 갱신하려면 [업데이트 안내](./docs/ko/getting-started/installation.md#업데이트)를 참고하세요.

Core는 SQLite에 세션 기록을 저장합니다. 설치 후에는 어느 디렉터리에서든 관리 명령으로 호스트별로 선택한 Core 스킬을 갱신할 수 있습니다.

Codex가 다른 대화에서 받은 요청은 원문과 출처를 확인할 수 있을 때 답변과 연결됩니다. 입력 기록이 누락돼도 Core는 답변을 보존합니다.

## 요청을 처리하는 과정

<img src="imgs/Ghost-ALICE_logo.png" alt="Ghost-ALICE OS 로고" width="160">

도구가 필요한 작업에서 응답 모델은 요청을 새로 해석하거나 해석을 바꾸면 자신이 이해한 목표와 제약을 보여 줍니다. 사용자는 작업 중에도 해석을 바로잡을 수 있습니다. 모델은 허용된 작업을 진행하고, 사용자가 정정하면 그 지시와 충돌하는 작업을 멈춥니다.

모델은 주장마다 원본 근거를 확인하고 답변 전체가 목적과 제약에 맞는지 판단한 뒤 호스트에 한 번 제출합니다. 호스트는 답변을 표시합니다. Core는 호스트가 Stop으로 보낸 답변을 원장에 저장합니다. 사후 검토가 필요하면 권한을 받은 검토 모델이 [저장된 답변을 조회해 판정합니다](./docs/ko/reference/reply-review.md).

단독 흐름은 [Core 아키텍처](./architecture_ko.md), 상세 계약은 [세션 게이트 매트릭스](./docs/ko/policies/session-gate-matrix.md)를 참고해 주세요.

## 애드온

애드온은 자체 저장소나 로컬 경로에서 설치합니다:

```bash
bash install.sh --addon-source <저장소-또는-경로>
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

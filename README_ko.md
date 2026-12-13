# Ghost-ALICE OS

[🇺🇸 English](./README.md) | [🇰🇷 한국어](./README_ko.md)

Ghost-ALICE는 Claude Code와 Codex가 어떤 명령을 실행했고 어떤 파일을 사용했는지 확인할 수 있게 해 줍니다.

## 빠른 시작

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

앱 종료 질문이 나오면 목록을 확인하고 종료에 동의할 때만 `y`와 Enter를 누르세요. 설치가 끝나면 앱을 다시 여세요.

[설치가 멈췄을 때](./docs/ko/getting-started/installation.md#설치가-멈췄을-때) · [운영체제별 설치 안내](./docs/ko/getting-started/installation.md)

## 버전 0.6.3

[v0.6.3 릴리스](https://github.com/AidALL/ghost-alice/releases/tag/v0.6.3) · [웹사이트](https://aidall.github.io/ghost-alice/index_ko.html) · [아키텍처](./architecture_ko.md)

v0.6.3을 그대로 설치하려면 릴리스 압축을 푼 폴더나 `v0.6.3` 태그를 체크아웃한 폴더에서 `bash install.sh --local-source`(Windows에서는 `.\install.cmd --local-source`)를 실행해 주세요. 운영체제별 명령은 [설치 안내](./docs/ko/getting-started/installation.md), 설치본과 로컬 저장소를 갱신하는 방법은 [업데이트](./docs/ko/getting-started/installation.md#업데이트)를 참고해 주세요.

Core는 SQLite에 세션 기록을 저장합니다. 설치 후에는 어느 디렉터리에서든 관리 명령으로 호스트별로 선택한 Core 스킬을 갱신할 수 있습니다.

## 거버넌스를 따르는 작업의 진행 방식

<img src="imgs/Ghost-ALICE_logo.png" alt="Ghost-ALICE OS 로고" width="160">

Ghost-ALICE는 사용자가 무엇을 요청했다고 응답 모델이 해석했는지, 어디까지 작업할 계획인지, 답변의 근거를 어떻게 확인했는지 기록합니다.

응답 모델은 인간 사용자의 목적과 제약을 유지하며 인간 사용자의 지시가 허가한 작업을 수행하고, 반대 근거가 필수 결과나 의존 관계에 영향을 주는지 판단합니다. 영향이 있으면 영향받은 작업을 수정하고, 근거가 뒷받침하는 결과와 미해결 요구는 보존합니다.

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

Ghost-ALICE 입력 경고와 doctor의 입력 목록은 [문제 해결](docs/ko/getting-started/troubleshooting.md#입력-경고와-doctor-목록)을 참고해 주세요.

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

# 문제 해결

[🇺🇸 English](../../getting-started/troubleshooting.md) | [🇰🇷 한국어](./troubleshooting.md)

[문서 목록](../README.md)

이 문서는 사용자가 Ghost-ALICE 설치·업데이트 중 저장소의 최신 문서를 가져오지 못할 때 따르는 복구 절차입니다. GitHub 위키의 홈 페이지가 이 온라인 안내로 연결하므로 로컬 저장소를 갱신하지 않고 조회하실 수 있습니다.

- 위키: [GitHub 위키 홈](https://github.com/AidALL/ghost-alice/wiki/홈)
- 저장소 사본: `docs/ko/getting-started/troubleshooting.md`

## 목차

- [Git 업데이트 복구](#git-업데이트-복구)
- [대상 증상](#대상-증상)
- [1. 신원 오류를 먼저 수정](#1-신원-오류를-먼저-수정)
- [2. 현재 상태 조회](#2-현재-상태-조회)
- [3. 로컬 변경을 버려도 될 때](#3-로컬-변경을-버려도-될-때)
- [4. 로컬 변경을 보존해야 할 때](#4-로컬-변경을-보존해야-할-때)
- [5. Git이 깨끗해진 뒤 인스톨러 실행](#5-git이-깨끗해진-뒤-인스톨러-실행)
- [6. 운영 원칙](#6-운영-원칙)
- [스킬 백업 뒤 설치 중단](#스킬-백업-뒤-설치-중단)
- [Git 훅 등록 실패](#git-훅-등록-실패)
- [네이티브 훅 신뢰와 재로드](#네이티브-훅-신뢰와-재로드)
- [런타임 바인딩 드리프트와 인터프리터 소실](#런타임-바인딩-드리프트와-인터프리터-소실)
- [Antigravity 플러그인 검증과 대화 기록 한계](#antigravity-플러그인-검증과-대화-기록-한계)
- [Aside 기록기, 로그인 루트와 원장 이관 장벽](#aside-기록기-로그인-루트와-원장-이관-장벽)
- [입력 기록과 진단](#입력-기록과-진단)

## Git 업데이트 복구

### 대상 증상

다음 메시지는 Git이 로컬 저장소를 갱신하다가 만난 문제입니다. 설치본만 갱신하려면 [설치 안내의 업데이트 명령](./installation.md#업데이트)을 어느 폴더에서든 실행할 수 있습니다. 로컬 저장소도 갱신하려면 아래에서 해당 증상을 찾아 주세요.

- `Committer identity unknown`
- `CONFLICT (content)`
- `CONFLICT (add/add)`
- `Automatic merge failed; fix conflicts and then commit the result.`
- `error: Your local changes to the following files would be overwritten by merge`
- `error: 다음 파일의 로컬 변경 사항을 병합 때문에 덮어 쓰게 됩니다` (한국어 로케일 Git이 표시하는 같은 오류)
- `## main...origin/main [ahead N, behind M]`
- `git status --short`에 `UU` 또는 `AA`가 보임

현재 브랜치를 원격 추적 브랜치까지 앞으로 옮길 수 있고 로컬 편집분을 보관하려면 체크아웃에서 다음 명령을 실행해 주세요.

```bash
cd ~/ghost-alice
bash install.sh --update-source
```

인스톨러는 이 명령에서 체크아웃의 추적·미추적 로컬 변경을 `git stash`에 저장하고 체크아웃을 fast-forward합니다. 저장한 stash는 인간 사용자가 검토하도록 보관합니다. 등록된 설치 원본에서 Git이 새 커밋을 병합하면 [병합 훅](./installation.md#설치-원본)이 자동 설치를 시도할 수 있습니다.

Windows에서는 같은 업데이트에 `.\install.cmd --update-source`를 실행합니다. PowerShell이 `cannot be loaded because running scripts is disabled`를 표시하면 래퍼가 `-NoP -EP Bypass`(`-NoProfile -ExecutionPolicy Bypass`의 축약형)로 PowerShell을 호출하고 사용자 또는 컴퓨터의 실행 정책을 변경하지 않습니다.

직접 실행한 `git pull`이 이미 막혀서 체크아웃이 `--update-source`를 받지 못하면 아래의 부트스트랩 단일 명령 업데이트를 실행합니다.

```bash
cd ~/ghost-alice && git fetch origin main && git show FETCH_HEAD:scripts/bootstrap-source-update.sh | /bin/bash -s --
```

부트스트랩 갱신기는 가져온 원격 blob에서 로컬 인스톨러와 독립적으로 실행됩니다. 소스의 추적·미추적 변경을 `git stash`에 저장하고 `~/ghost-alice`를 fast-forward한 뒤 갱신된 인스톨러를 실행합니다. 체크아웃 위치가 기본값이 아니면 명령 앞에 `GHOST_ALICE_SOURCE_DIR=/path/to/ghost-alice`를 설정합니다.

### 1. 신원 오류를 먼저 수정

`Committer identity unknown`은 작성자 신원이 없어 Git이 병합 커밋을 생성하지 못한다는 뜻입니다. 본인 계정 값으로 한 번 설정합니다.

```bash
git config --global user.email "you@example.com"
git config --global user.name "your-name"
```

병합 충돌이 이미 시작됐다면 신원을 설정한 직후 `git pull`을 반복하지 마세요. 먼저 2단계에서 상태를 확인하고, 인간 사용자가 체크아웃의 로컬 변경을 버릴지 보존할지 결정한 결과에 따라 3단계 또는 4단계를 실행해 주세요.

### 2. 현재 상태 조회

```bash
git status --short --branch
git diff --name-only --diff-filter=U
```

`UU` 또는 `AA`가 보이면 체크아웃은 이미 병합 충돌 상태입니다. 인간 사용자가 체크아웃의 로컬 변경을 보존할지 버릴지 먼저 결정합니다.

### 3. 로컬 변경을 버려도 될 때

배포용 복제본이나 인스톨러 전용 복제본 등에서 인간 사용자가 체크아웃의 로컬 변경을 버려도 된다고 결정한 경우에만 이 절차를 사용합니다.

`git status --short`에 이미 `UU` 또는 `AA`가 있으면 먼저 병합을 중단합니다.

```bash
git merge --abort
```

그다음 `origin`을 다시 fetch하고 로컬 체크아웃을 공개 `main`과 일치시킵니다.

```bash
git fetch origin
git reset --hard origin/main
git clean -nd
git clean -fd
git pull --ff-only
```

주의 사항:

- `git reset --hard origin/main`은 현재 브랜치를 `origin/main`으로 이동하고 추적 파일의 내용을 그 커밋의 내용으로 교체합니다.
- `git clean -nd`는 삭제 미리보기입니다.
- `git clean -fd`는 미추적 파일과 디렉터리를 실제로 삭제합니다. 미리보기에 인간 사용자가 보존하려는 항목이 있으면 실행하지 않습니다.

### 4. 로컬 변경을 보존해야 할 때

로컬 문서·스킬·스크립트를 편집했다면 파괴적인 reset을 먼저 실행하지 않습니다. 안전한 소스 업데이트 명령을 사용하거나 백업 브랜치를 생성하고 diff를 저장합니다.

일반 fast-forward 업데이트의 권장 절차:

```bash
cd ~/ghost-alice
bash install.sh --update-source
git stash list
git stash show -p stash@{0}
```

로컬 인스톨러에 업데이트 옵션이 없으면 위 [Git 업데이트 복구](#git-업데이트-복구)의 부트스트랩 업데이트를 사용해 주세요.

인스톨러의 `--update-source`가 stash에 저장한 로컬 변경을 인간 사용자가 여전히 원할 때만 stash를 다시 적용합니다.

```bash
git stash pop stash@{0}
```

수동 백업 절차:

```bash
git status --short --branch
git branch backup/before-update-YYYYMMDD-HHMM
git diff > ghost-alice-local.diff
git diff --staged > ghost-alice-local-staged.diff
```

그다음 `git status --short --branch`, 충돌 파일 목록과 두 diff 파일을 관리자에게 공유합니다. 직접 해결하시려면 충돌 표시를 삭제하고 테스트를 실행한 뒤 결과를 커밋해 주세요.

### 5. Git이 깨끗해진 뒤 인스톨러 실행

첫 설치를 마치기 전에 Git이 멈췄다면, 복구한 체크아웃에서 [빠른 설치](./installation.md#빠른-설치)의 `bash install.sh` 또는 `.\install.cmd`를 실행해 주세요.

기존 설치를 갱신하려면 아래 명령으로 감지된 모든 호스트(Claude Code, Codex, Antigravity, Aside)를 함께 갱신하고 결과를 확인해 주세요. 옵션 2 프로젝트 전용 설치본은 `ghost-alice project doctor HOST --project PATH`로 점검합니다. Windows 예시는 명령 프롬프트용입니다. PowerShell에서는 [업데이트 안내](./installation.md#업데이트)의 명령을 사용해 주세요.

```bash
~/.ghost-alice/bin/ghost-alice update
~/.ghost-alice/bin/ghost-alice --doctor
~/.ghost-alice/bin/ghost-alice --status
```

```cmd
"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" update
"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" --doctor
"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" --status
```

`Doctor` 또는 `Status`가 병합 대기(`pending-merge`) 경고를 표시하면, 인스톨러가 설치 중에 보호용 백업을 생성했다는 뜻입니다. 새 Claude Code/Codex 세션에서 백업된 변경의 검토를 요청해 주세요. 응답 모델이 merge-companion을 따라 선택지를 설명하면 인간 사용자가 무엇을 유지할지 결정합니다.

### 6. 운영 원칙

- `git pull`이 병합 충돌을 일으키면 인스톨러가 사용자 대신 그 충돌을 해결하지 못합니다.
- 막힌 사용자를 위한 안내가 저장소 안에만 있으면 부족합니다. 관리자는 위키에 이 안내의 온라인 링크를 유지해, 사용자가 pull 없이 조회할 수 있게 합니다.
- 복구 중인 체크아웃에서 `git status --short`가 `UU`나 `AA`를 표시하면 충돌한 파일을 해결한 뒤 그 체크아웃의 설치 스크립트를 실행해 주세요.

## 스킬 백업 뒤 설치 중단

인스톨러가 `jailbreak-detector`처럼 제공이 끝난 스킬을 제거하다가 멈추면 화면에 표시된 상세 로그에서 `retired-incomplete`가 적힌 줄을 찾아 주세요. 호스트, 원래 경로(`path`), 이유(`reason`)와 오류 내용(`errors`)을 확인해 주세요. 인스톨러는 변경이 없는 관리 스킬을 설치 경로에서 바로 삭제합니다. 삭제 후 설치 기록 갱신에 실패했다면 같은 명령을 다시 실행해 남은 참조를 정리해 주세요. 이동 기록이 있는 항목은 [복구에 필요한 파일](../reference/installer-architecture.md#폐기와-최종-정리)을 그대로 두세요.

- 로그에 `install.lock`을 보유한 프로세스와 그 직계 자식만 기록을 쓸 수 있다고 나오면 이전 인스톨러가 종료될 때까지 기다려 주세요. 잠금 파일, 백업과 `work.json`은 그대로 두세요. 제공이 끝난 스킬의 정리를 마치려면 [v0.6.2](https://github.com/AidALL/ghost-alice/releases/tag/v0.6.2) 이상의 인스톨러를 실행해 주세요. `--local-source`를 사용한다면 선택한 폴더의 인스톨러 버전을 확인해 주세요.
- 설치 원본이 등록돼 있고 요청한 호스트마다 현재도 제공하는 Core 스킬이 하나 이상 있으면 [업데이트](./installation.md#업데이트) 명령으로 호스트별 선택을 유지할 수 있습니다. 자동 설치를 다시 하려면 저장소 폴더에서 `bash install.sh`를, Windows PowerShell에서는 `.\install.cmd`를 실행해 주세요. 스킬 이름을 생략하면 기본 Core 스킬 전체를 설치합니다. 이전에 호스트나 스킬을 지정했다면 제공이 끝난 스킬을 빼고 다시 지정하세요.
- `retirement-content-changed` 또는 `retirement-path-collision`이 나오면 두 경로를 그대로 두세요. 재실행하기 전에 로그에 나온 원래 경로와 백업 경로를 실제 파일과 대조해 주세요. 기록한 내용과 파일이 다르거나 두 경로에 모두 파일이 있으면 인스톨러가 다시 멈춥니다.

## Git 훅 등록 실패

인스톨러는 설치 원본 저장소의 공용 설정 파일에 `core.hooksPath`를 작성하지 못하거나 `~/.ghost-alice/git-hooks`의 파일을 작성하지 못하면 설치를 종료 코드 1로 중단합니다. 중단하기 전에 이 폴더의 파일을 복원하므로 설치 기록, 설치된 파일과 Git 설정은 바뀌지 않습니다. 안내문은 Git의 오류와 설정 파일을 표시하고, 그 파일 옆에 `config.lock`이 있으면 이 파일도 표시합니다.

1. 안내문이 `config.lock`을 표시하면 그 저장소에서 실행 중인 Git 명령이 없는지 확인한 뒤 이 파일만 삭제해 주세요.
2. 권한 오류이면 표시된 파일이나 폴더를 작성할 수 있도록 권한을 변경하거나, 파일을 작성할 수 있는 체크아웃에서 `--adopt-source`를 지정해 설치해 주세요.
3. 같은 설치 명령을 다시 실행해 주세요.

## 네이티브 훅 신뢰와 재로드

다섯 가지 독립 검증 상태(`installed`, `configured`, `runtime_started`, `host_adopted`, `recording_verified`)와 Codex의 훅 신뢰 상태를 따로 확인합니다. 신규 Claude Code와 Codex 훅은 검증된 Python을 `-I -B -X utf8`로 직접 실행하고 구조화된 `ghost-alice-hook-invocation.v2` 내부 JSON 페이로드를 사용하며, 3단계 소유권 분류(`verified_owned`, `recognized_legacy`, `candidate`, 그리고 `unowned`)가 `iterm2/cc-status` 같은 비소유 훅을 그대로 보존합니다. Windows에서 Codex는 `hooks.state`에 기록된 Windows 경로로 훅을 찾습니다. 저장된 경로에 슬래시(`/`)가 있으면 해시가 일치해도 Codex가 해당 훅을 `untrusted`로 표시할 수 있습니다. `modified`는 저장된 해시가 현재 훅과 일치하지 않는다는 뜻입니다.

1. 로컬 설정을 백업하고 Core 인스톨러를 실행합니다. 인스톨러는 이전 경로 키를 옮기고 훅의 비활성화 설정과 무관한 훅 항목을 보존합니다. 관리 대상 명령을 교체할 때는 저장된 `trusted_hash`가 이전 명령의 해시와 일치하는 경우에만 갱신합니다. 다시 로드한 뒤에도 Codex가 신뢰 여부를 물으면 명령을 확인한 후 결정합니다. 이전 등록이 여러 개여서 설정을 하나로 정할 수 없으면 새 훅은 비활성화됩니다. Codex에서 명령을 확인한 뒤 필요한 훅만 켭니다.
2. 호스트의 재로드 기능을 사용합니다. 실행 중인 호스트가 이전 명령이나 신뢰 항목을 계속 사용하면 앱을 완전히 종료한 뒤 다시 엽니다. 새 대화를 만드는 것만으로 재로드가 입증되지는 않습니다.
3. 해당 세션의 다음 실제 입력과 라우팅을 관측합니다. 설치 파일과 별도 진단 프로세스만으로 현재 호스트가 무엇을 호출했는지 판단하지 않습니다.

Ghost-ALICE 훅과 감사 기록을 켜 둡니다. 훅 등록이 누락됐다면 1단계를 다시 진행합니다. 이미 마친 업무 검증은 [근거 재사용 규칙](../../../architecture_ko.md#근거와-네이티브-표시)에 따라 재사용합니다.

## 런타임 바인딩 드리프트와 인터프리터 소실

정적 진단 명령(`--doctor`, `--status`, `--help`, `--list`)은 `install.sh`와 `install.ps1` 어느 쪽에서도 Python을 자동 설치하지 않습니다. Python 3.11 이상이 없으면 Python 3.11 이상을 직접 설치하거나 선행 프로그램을 준비하는 설치 명령(`bash install.sh` 또는 `.\install.cmd`)을 실행해 주세요. Windows에서는 실행 전에 `WindowsApps` 재분석 지점을 5종으로 사전 분류하여 `Microsoft.DesktopAppInstaller` 스토어 리디렉터(`python.exe`/`python3.exe`)가 Microsoft Store를 띄우지 않게 거부하고, `pwsh.exe`처럼 정상 동작하는 앱 실행 별칭은 그대로 사용합니다.

Homebrew `Cellar` 업그레이드나 Windows `WindowsApps` 패키지 버전 갱신 등으로 설치된 Python 또는 Node 인터프리터가 이동하거나 호환되지 않게 바뀌면 `--doctor`는 설정을 고치지 않고 `registered_missing`, `fallback_available`, `selected_provider`, `selection_source`를 구분해 보고합니다. 사용자가 명시한 `GHOST_ALICE_PYTHON`이 소실되거나 조건에 맞지 않으면 묵시적으로 덮어쓰지 않고 `--doctor`에 별도로 보존해 보고합니다. 소비자별 능력 검증은 독립적입니다. Core·훅·Aside·Antigravity는 Python 3.11 이상을 요구하며, 선택적인 macOS 문맥 게이트웨이는 `compression.zstd`가 동작하는 Python 3.14 이상을 요구합니다. Node 해석 역시 호스트별로 격리되어 Codex `config.toml`의 `NODE_REPL_NODE_PATH`를 Claude Code 대체 후보로 쓰지 않습니다. 호환 런타임을 확보한 뒤 `~/.ghost-alice/bin/ghost-alice update`(Windows: `"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" update`)를 실행하거나 Antigravity·Aside 사용자 어댑터에 `--repair`를 실행하면 훅과 실행기를 트랜잭션 방식으로 다시 바인딩합니다.

## Antigravity 플러그인 검증과 대화 기록 한계

Antigravity의 전역 1A 플러그인(`~/.gemini/config/plugins/ghost-alice/`)에 대해 `--doctor`는 순수 Python 6단계 검증기를 실행하여 `files_present`, `structure_valid`, `config_registered`, `user_enabled`, `surface_loaded`, `hook_executed`를 각각 보고하고, `agy` CLI가 설치돼 있으면 선택적 보조 검증 결과도 함께 보고합니다. Ghost-ALICE는 `~/.gemini/config/config.json`을 읽기 전용으로만 조회하며 사용자 플러그인 활성화 설정을 수정하지 않습니다. `config_registered`가 `unregistered`이거나 `user_enabled`가 `disabled`이면 인스톨러가 `config.json`을 고치기를 기다리지 말고 Antigravity 안에서 플러그인을 직접 활성화해 주세요.

턴이 진행되는 동안 `platforms/antigravity/intent.py`는 훅이 지정한 `transcriptPath` 파일만 읽으며 형제 대화 기록 파일로 대체하지 않습니다. `PreInvocation` 시점에 대화 기록 플러시가 늦어지면 필요한 경우에만 `GHOST_ALICE_TRANSCRIPT_WAIT_MS`(최대 400ms 제한)를 설정할 수 있습니다. `Stop`에서 `USER_CANCELED` 또는 `ERROR`로 끝난 턴은 이후 호출이 오복구하지 못하도록 종결 표지(`CANCELED`/`FAILED`)를 기록하며, 지정 전사가 잘렸거나 최종 유휴 완료 없이 계속 실행 중인 턴(`continuationActive: true`)은 부분 응답을 오확정하거나 일괄 취소하지 않고 `UNRESOLVED` 상태로 남깁니다.

## Aside 기록기, 로그인 루트와 원장 이관 장벽

Aside 프로필 어댑터는 숫자 프로필을 정규 `ProfileId`(`"0"` 또는 0으로 시작하지 않는 ASCII 숫자, `"00"`·`"01"` 거부)로 검증하고, 가상 홈(`~/.aside/runtime/home`) 소유권과 쓰기 전 바인딩 충돌을 검사합니다. 기록기가 일시적 SQLite 잠금이나 검증 불일치(`ValueError`)를 만나면 프로필 커서를 전진시키지 않아 잠금 턴은 안전하게 재시도되고 불일치는 드러납니다. Windows에서 Aside 시작 항목은 `SHGetKnownFolderPath(FOLDERID_Startup)`을 사용하며 가시 콘솔 창을 유지하고, Linux에서는 `$XDG_CONFIG_HOME/autostart`(또는 `~/.config/autostart`), macOS에서는 `~/Library/LaunchAgents`를 사용합니다.

원장 쓰기가 `MigrationBarrierActive`로 거부되면 진행 중이거나 중단된 원장 이관이 `~/.ghost-alice/ledger-migration-barrier.json`을 남겼거나 장벽 파일이 손상되어(fail-closed 보호) 새 쓰기를 차단한 상태입니다. 이동이 끝나지 않았을 수 있으므로 장벽 파일을 임의로 삭제하지 말고, 다음 잠금 명령(`~/.ghost-alice/bin/ghost-alice update` 또는 `--repair`)을 실행해 확정 전 변경을 원복하거나 확정 후 참여자 준비를 재개한 뒤 장벽을 안전하게 해제해 주세요. 교차 볼륨 게시 중 중단으로 대상 옆에 `.ghost-alice-install-rollback` 폴더가 남은 경우에도 다음 잠금 복구가 처리하도록 그대로 두세요.

## 입력 기록과 진단

Claude Code와 Codex의 입력 훅은 비어 있지 않은 프롬프트를 수신할 때 기록합니다. Claude Code에서 대화 기록 행을 아직 찾지 못해도 이미 접수한 입력의 ID는 유효합니다. 원문이 같다는 이유로 다른 행에 연결하지 않습니다.

설치 폴더에서 `bash install.sh --doctor` 또는 Windows의 `.\install.cmd --doctor`를 실행하세요. `native-intake-failures`는 Claude Code의 대화 기록 행을 연결하다가 발생한 예외의 종류, 횟수와 마지막 시각을 세션별로 보여 줍니다. 같은 오류가 늘어나면 민감한 내용을 가리고 해당 진단 항목을 관리자에게 전달하세요. 원장은 직접 수정하지 마세요.

Doctor는 `hook-failures` 항목에서 최근 14일 동안 호스트 폴더의 훅 로그에 기록된 실패를 조회합니다. 집계 대상은 원장 대신 훅 로그에 기록된 입력 접수 실패, 자식 프로세스 시작 실패, Stop 공지 준비 실패, 이전 훅이 보고한 Stop 안내 파일 저장 실패입니다. 같은 로그 행에 실패 필드가 여러 개 있어도 호출 건수는 중복 합산하지 않습니다. Doctor는 실패 시각이 최근인 세션을 최대 다섯 개 표시하며 세션별 건수와 마지막 실패 내용을 보고합니다. 원장에 기록된 입력 접수 실패 집계와 응답 모델의 작업에 관한 Stop 판정은 이 건수에 합산하지 않습니다.

Doctor는 `intake-hook-degraded` 항목에서 선택한 플랫폼의 설정에 지정된 원장 루트 아래 `ledger-degraded.json`을 조회하여 세션, 기록된 사유, 시각을 보고합니다. 입력 훅은 입력 저장 뒤 세션 식별 정보 생성에 실패한 경우에도 이 표지를 기록할 수 있으며, 표지 삭제에 실패하면 파일이 남을 수 있습니다. 따라서 현재 표지는 입력 미저장이나 전체 실패 이력을 입증하지 않습니다. Doctor는 파일 조회·파싱에 실패한 로그와 표지를 보고하고 원본 기록을 보존합니다. 이 목록은 `overall`과 종료 코드를 변경하지 않습니다. Doctor의 임시 golden 시험은 현재 런타임 동작을 별도로 검사합니다.

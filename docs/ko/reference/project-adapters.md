# 모든 프로젝트에서 Aside와 Antigravity 사용하기

[🇺🇸 English](../../reference/project-adapters.md) | [🇰🇷 한국어](./project-adapters.md)

[설치 안내](../getting-started/installation.md)

[기본 설치](../getting-started/installation.md#빠른-설치)는 Claude Code, Codex와 함께 Antigravity와 Aside를 감지합니다. 두 앱의 공통 지침과 Core 스킬은 `~/.ghost-alice/adapters/`에 설치하고 관리 파일은 `manifest.json`에 기록합니다. 기존 프로젝트와 새 프로젝트 모두 따로 설정할 필요가 없습니다. 프로젝트 폴더와 앱 실행 파일은 변경하지 않습니다.

설치 전에 각 앱을 한 번씩 열어 주세요. 설치기는 `~/.gemini/antigravity/`, `~/.gemini/antigravity-ide/`, `~/.gemini/antigravity-cli/` 중 하나가 있으면 Antigravity를 감지합니다. 공용 설정 폴더 `~/.gemini/config/`만으로는 Antigravity를 감지하지 않습니다. Aside는 `~/.aside/u/` 아래에서 숫자로 된 프로필 폴더를 찾습니다.

## 자동으로 실행되는 기능

- **Aside**는 `~/.aside/u/N/` 아래 정규 숫자 프로필(`0` 또는 0으로 시작하지 않는 ASCII 숫자)마다 `AGENTS.md`에 관리 블록을 추가하고 `skills/ghost-alice/`에 스킬을 설치합니다. macOS에서는 `~/Library/LaunchAgents/org.ghost-alice.aside.N.plist`와 `Ghost-ALICE Aside N` 실행기를, Linux에서는 `$XDG_CONFIG_HOME/autostart/ghost-alice-aside-N.desktop`(기본 `~/.config/autostart`)을, Windows에서는 Startup 알려진 폴더의 가시 콘솔 `Ghost-ALICE Aside N.cmd`를 사용합니다. 기록기는 Python을 `-I -B -X utf8`로 실행하고 프로필의 `state.db`를 읽기 전용으로 엽니다. Browser `User Data`는 건드리지 않습니다. 관리 기록기는 `~/.aside/runtime/home`을 포함한 계정 홈과 설치본의 등록 원장을 쓰기 전에 확인합니다. 관리 기록기를 재시작할 때 `AsideWatcherParticipant`가 PID, 수명 토큰, 원장 경로와 이관 세대를 확인한 뒤 쓰기를 허용합니다.
- **Antigravity**에는 `~/.gemini/config/plugins/ghost-alice/` 아래에 전역 플러그인(`plugin.json`, 검증된 Python `-I -B -X utf8`을 직접 호출하는 `SessionStart`·`PreInvocation`·`Stop` 루트 `hooks.json`, `trigger: always_on`이 설정된 `rules/ghost-alice.md`, `skills/ghost-alice/SKILL.md`)과 기존 `~/.gemini/config/` 호환 파일을 함께 설치합니다. 순수 Python 6단계 검증기(`files_present`, `structure_valid`, `config_registered`, `user_enabled`, `surface_loaded`, `hook_executed`)는 `~/.gemini/config/config.json`을 엄격히 읽기 전용으로만 조회하여 사용자 활성화 설정을 수정하지 않으며, `agy` CLI가 설치된 경우에만 선택적 보조 검증(`agy plugin validate`)을 실행합니다. 훅은 `conversationId`를 정규 UUID 호스트 전용 후보로 검증하고(공용 `session_identity.PAYLOAD_KEYS`를 오염시키지 않음), 쓰기 전 바인딩 충돌을 검사하며, 전역 훅과 프로젝트 훅이 같은 턴을 보내도 한 번만 기록합니다. 설치기는 `~/.gemini/config/config.json`, 다른 플러그인, 다른 훅과 신뢰 설정을 그대로 둡니다.

## 앱 업데이트 후 점검

Aside 기록기는 조회할 때마다 데이터베이스 연결을 닫고 일시적 SQLite 잠금이나 검증 불일치(`ValueError`) 시 커서를 전진시키지 않은 채 재시도하거나 오류를 보존합니다. 앱 업데이트로 사용자 설정이 초기화되거나 데이터베이스 형식이 달라질 수 있습니다. 파일이 사라지면 `ghost-alice update`나 기본 설치를 다시 실행하세요. 다른 지침을 보존하고 사용자가 편집한 관리 파일은 덮어쓰지 않습니다. 설치기의 `--doctor`는 순수 Python 6단계 Antigravity 플러그인 검증과 Aside 파일·스키마 점검을 수행하고 다섯 가지 독립 상태(`installed`, `configured`, `runtime_started`, `host_adopted`, `recording_verified`)를 보고합니다. 형식이 호환되지 않으면 기록기를 갱신해야 합니다. 파일 점검만으로는 앱이 지침을 읽었는지 확인할 수 없습니다.

전체 제거 시 소유권을 확인한 관리 기록기를 중지하고 현재 OS가 승인한 위치에서 변경되지 않은 로그인 항목을 삭제합니다. 이전 로그인 경로가 더 이상 승인되지 않으면 기존 항목을 보존하고 경고합니다. 설치기는 Antigravity 플러그인과 관리 호환 파일을 포함한 관리 어댑터 파일을 정리합니다. `~/.gemini/config/config.json`, 원장과 별도로 설치한 프로젝트는 남습니다.

## 특정 프로젝트에만 설치하는 선택 사항

특정 폴더만 연동할 때 이 절차를 사용하세요. 계정 전체에 설치했다면 아래의 앱별 기록 조건부터 읽어도 됩니다.

Python 3.11 이상이 필요합니다. 체크아웃에서는 Git으로 파일을 열거합니다. 설치된 Core 패키지는 검증한 파일 목록을 사용하므로 Git 없이도 작동합니다. `path/to/project`를 앱에서 여는 기존 프로젝트 폴더 경로로 바꾸세요. 한 호스트만 사용한다면 명령에 그 호스트의 이름만 남기세요. 기본 진입점은 Core 설치 후 어느 폴더에서나 실행할 수 있는 `ghost-alice project`이며, 저장소 체크아웃의 `scripts/project_adapters.py`는 `_shared/installer/adapter_install.py`로 위임하는 얇은 호환 래퍼로 유지됩니다.

~~~sh
~/.ghost-alice/bin/ghost-alice project install aside antigravity --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project status aside antigravity --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project doctor aside antigravity --project "path/to/project"
~~~

지원하는 하위 명령은 `install`, `status`, `doctor`, `update`, `repair`, `uninstall`입니다. Windows에서는 `"%USERPROFILE%\.ghost-alice\bin\ghost-alice.cmd" project <action> HOST [HOST ...] --project "C:\path\to\project"`를 실행하세요. 저장소 체크아웃에서는 `python -I -B -X utf8 scripts/project_adapters.py <action> aside antigravity --project "path/to/project"`가 같은 공용 구현을 실행합니다.

설치기는 프로젝트 루트의 `AGENTS.md`에 선택한 앱의 관리 블록을 넣고 공통 계약을 `.agents/ghost-alice/common-governance.md`에 복사합니다. 두 앱은 `.agents/skills/` 아래의 Core 스킬과 지원 코드를 공유합니다. 프로젝트 훅은 `/bin/sh -c` 래퍼 없이 검증된 Python `-I -B -X utf8` 명령을 직접 생성합니다. 전역 설치와 앱 실행 상태는 건드리지 않습니다. 다른 앱도 같은 프로젝트의 스킬을 발견할 수 있습니다.

## 앱에서 확인하기

- [Aside 프로젝트](https://docs.aside.com/help/how-aside-works)에서 프로젝트 폴더를 열고 새 작업에 공통 계약의 경로와 `task-router`의 첫 제목을 물어 원본과 대조하세요. 자동으로 나타나지 않는 스킬은 지침에 따라 `.agents/skills/<name>/SKILL.md`에서 직접 읽습니다. 적용 범위는 해당 프로젝트입니다.
- [Antigravity](https://antigravity.google/docs/customization-discovery/)에서는 같은 폴더를 작업공간 루트로 열고 새 대화에서 확인하세요. 제한 모드에서는 프로젝트 훅이 차단될 수 있습니다. 설치기는 신뢰 설정을 바꾸지 않습니다.

`doctor`는 설치 파일과 소스를 비교하고 관찰 파일이 있으면 이벤트 이름을 표시합니다. 새 대화에서 앱의 실제 동작을 별도로 확인하세요.

## Aside 입력과 답변 기록

어댑터를 설치한 프로젝트 폴더에서 실행하세요. `0`은 `~/.aside/u/` 아래의 로컬 프로필 번호로, `TASK_ID`는 첫 명령이 표시한 작업 ID로 바꾸세요. 두 번째 명령은 선택한 작업에서 완료된 텍스트 요청과 답변을 설정된 Core 원장에 저장합니다. `--watch`를 추가하면 Ctrl+C를 누를 때까지 해당 작업을 확인합니다. 설치만 하면 기록은 시작되지 않습니다.

~~~sh
python -I -B -X utf8 .agents/ghost-alice/aside_sync.py --profile 0 --list
python -I -B -X utf8 .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID
~~~

아래 첫 명령은 10분 동안 0.5초마다 새 프로젝트 작업을 확인하고 시작 시점에 있었던 작업은 제외합니다. 삭제된 행 번호를 재사용하면 새 작업을 놓칠 수 있습니다. 잠금·이관 장벽·기록 실패가 발생하면 해당 커서를 유지하고 재시도합니다. 두 번째 명령은 지정한 작업에 미완료 입력이 하나로 확정될 때만 그 입력의 영수증을 반환합니다. 중단된 입력에는 답변이 남지 않을 수 있습니다.

전역 프로필 기록기는 현재 동의 기간에 `profile-watch` 입력을 기록한 `tasks-page` 세션만 재시작 후 계속 추적합니다. 기록기는 작업을 다시 추적하거나 자동으로 준비한 턴을 마무리하기 전에 등록 토큰의 해시를 확인합니다. 동의 철회 후 새로 등록하면 이전 등록의 작업을 다시 추적하거나 철회 기간에 생긴 턴을 가져올 수 없습니다. 일회성 가져오기나 영수증만으로 후속 턴을 수집하지 않습니다. 미완료 영수증만 있는 기존 작업이나 `new-tab` 작업에서는 해당 영수증과 일치하는 턴만 마무리합니다. 비공개·임시·분리·분기·자동화 작업은 계속 제외합니다. 구버전 `tasks-page` 입력에 명시적인 동의 근거가 없으면 기록기가 자동으로 이어받지 않습니다. 사용자는 미완료 입력을 `--receipt`로 다시 선택하거나 `--session-id`로 작업을 명시해 가져올 수 있습니다.

~~~sh
python -I -B -X utf8 .agents/ghost-alice/aside_sync.py --profile 0 --watch-project --watch-seconds 600
python -I -B -X utf8 .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID --receipt
python -I -B -X utf8 .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID --watch --watch-seconds 180 --exchange
~~~

세 번째 명령은 프로젝트 파일 도구를 사용할 수 있을 때 한 턴의 등록 정보를 주고받습니다. 운영자가 해당 작업의 정확한 ID와 명령이 출력한 새 폴더 이름을 모델에 전달합니다. 모델은 `receipt.json`의 ID를 확인하고 프로젝트 지침에 따라 `selection.json`에 여섯 문자열을 작성합니다. 이 방식은 경계 계약이 있는 일반 실행 작업 하나와 사용자 기준 하나를 선택하고 남은 작업이 없다고 선언합니다. Core가 입력 ID와 원장 버전을 확인해 해석과 경로를 함께 등록하면 모델은 `result.json`에서 같은 입력과 `ready` 상태를 확인합니다. 프로젝트에 쓸 수 있는 다른 참여자도 선택을 제출할 수 있으므로 신뢰하는 참여자만 있는 프로젝트에서 폴더를 비공개로 유지하세요. 턴 종료나 시간 초과로 교환이 끝나도 파일은 남습니다.

~~~text
receipt.json → selection.json → result.json
~~~

어댑터는 Aside의 로컬 `state.db`를 읽기 전용으로 열어 프로젝트 폴더와 작업 디렉터리를 대조합니다. 작업 페이지에서 시작한 분기 없는 사용자 작업 중 턴마다 사용자 메시지 하나와 최종 텍스트 답변 하나가 있는 경우를 지원합니다. 비공개·임시 작업과 프로젝트에서 분리한 작업은 제외합니다. 중단·재개·추가 지시·미완료 또는 지원하지 않는 형식의 턴은 `skipped`에 집계합니다. 앱의 저장 형식이 바뀌면 어댑터도 수정해야 할 수 있습니다. 재실행해도 기존 키를 유지하고 ID가 충돌하면 이번 저장 전체를 취소합니다.

Core는 작업 ID와 `source_profile`을 저장합니다. UTF-8이 손상됐거나 JSON 키가 중복된 턴은 건너뜁니다. 프로필이 다르거나 불명확하면 추가 기록을 중단합니다. 프로필이 누락된 과거 `new-tab` 답변은 입력 키의 프로필·턴·시작 경로, 연결된 입력 이벤트와 프롬프트 다이제스트가 모두 일치해야 인정합니다. 작업 ID가 겹치는 프로필은 서로 다른 원장 폴더를 사용하세요.

사용자 역할은 Aside의 입력 경로를 뜻합니다. 다른 앱이 붙여 넣은 문구와 사람이 쓴 문구를 구별할 수 없습니다. 앱에서 관측한 관계는 `host-turn`, 모델이 같은 입력을 답변 대상으로 지정한 경우는 `explicit`으로 표시합니다. 어느 쪽도 사람의 승인 권한을 부여하지 않습니다. 조회할 때는 `GHOST_ALICE_PLATFORM=aside`, `GHOST_ALICE_SESSION_ID`에 정확한 작업 ID, `GHOST_ALICE_SESSION_INTENT_ROOT`에 원장 폴더의 절대 경로를 설정한 뒤 `.agents/skills/_shared/completion_assessment.py trace-replies`를 실행하세요. 프로젝트 어댑터를 삭제해도 원장은 남습니다.

## Antigravity 입력과 답변 기록

입력 기록은 기본적으로 꺼져 있습니다. 첫 명령으로 켜고 두 번째 명령으로 끕니다. 옵션을 생략하면 기존 설정을 유지합니다. 이벤트 관찰과 별도로 설정할 수 있습니다.

~~~sh
~/.ghost-alice/bin/ghost-alice project install antigravity --intent --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project install antigravity --no-intent --project "path/to/project"
~~~

[Antigravity 훅](https://antigravity.google/docs/hooks/)은 세션 ID와 작업 공간을 전달합니다. 어댑터는 `SessionStart`에서 세션 영수증을 요청합니다. `PreInvocation`에서는 설치본과 원장, 작업 공간과 지정 전사를 검사하고 가장 최근에 완료된 명시적 사용자 단계의 원문을 입력과 대조합니다. 파일 생성이나 행 기록이 지연되면 `GHOST_ALICE_TRANSCRIPT_WAIT_MS`에 따라 최대 400ms까지 기다립니다. 같은 단계의 재시도에서는 입력 ID를 재사용하고 중단으로 누락된 `pending` 기록을 복원할 수 있습니다. 다음 단계에서 같은 문장을 보내면 새 입력으로 기록합니다.

프로젝트 훅과 전역 훅은 `session-checks.sqlite3`에서 전달 순서를 조정합니다. 발신자는 쓰기 잠금을 잡고 대기 키와 입력 ID, 다이제스트를 확인한 뒤 표준 출력의 flush가 성공하면 `emitted`를 커밋합니다. flush가 실패하면 대기 상태를 유지합니다. 출력 후 커밋 전 프로세스가 중단되면 다시 전달될 수 있습니다. 호스트 수신 여부는 별도의 호스트 증거로만 확인합니다. 해석을 기록하기 전에 영수증과 최근 입력을 확인하세요.

`Stop`은 최근 관측 입력과 일치하고 `terminationReason=NO_TOOL_CALL`, `fullyIdle=true`, `continuationActive=false`를 모두 명시해야 합니다. 지정 전사의 해당 턴이 온전하고 마지막 행이 도구 호출 없이 완료된 모델 응답이어야 합니다. `USER_CANCELED`와 `ERROR`는 관측한 턴에 각각 `CANCELED`와 `FAILED`를 남깁니다. 종결 근거가 부족하면 어댑터가 턴을 식별하고 기록할 수 있을 때 `UNRESOLVED`를 남깁니다. 이미 본 부분 응답이 그대로 남아 있으면 확정하지 않습니다. 같은 턴의 후속 정상 Stop과 새로 완성된 응답 근거가 필요합니다. 종결 상태를 읽을 수 없으면 답변 확정을 중단합니다. 이전 Stop이 누락돼도 다음 입력으로 이전 응답을 복구하지 않습니다.

어댑터는 현재 대화의 로그 폴더에서 훅의 `transcriptPath`가 지정한 파일만 읽습니다. `transcript.jsonl`과 `transcript_full.jsonl`을 모두 지원합니다. 지정된 파일이 불완전해도 다른 파일로 대체하지 않습니다. 축약 로그에서 잘린 긴 요청이 전체 로그에는 온전히 남을 수 있습니다.

## Antigravity 이벤트 관찰

처음 설치할 때 관찰은 꺼져 있습니다. 아래 첫 명령으로 켜고 둘째 명령으로 끕니다. 옵션을 생략하면 기존 설정을 유지합니다.

~~~sh
~/.ghost-alice/bin/ghost-alice project install antigravity --observe --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project install antigravity --no-observe --project "path/to/project"
~~~

관찰을 켜면 설치기가 `.agents/hooks.json`에 로컬 Python과 프로젝트의 절대 경로를 사용하는 직접 Python `-I -B -X utf8` `ghost-alice` 항목을 추가합니다. 이동 후에는 `project update` 또는 `project install`을 다시 실행하세요. 공유 저장소에 올리기 전에 로컬 경로와 관찰 파일을 확인하세요.

[Antigravity 훅](https://antigravity.google/docs/hooks/)은 세션 시작, 모델 호출 전후, 도구 실행 전후, 실행 루프 종료를 알립니다. 관찰기는 `.agents/ghost-alice/observations/`에 종류별 최신 샘플 하나씩만 저장합니다. 이벤트 종류, 제공된 호출 번호, 정해진 종료 사유 및 전체 유휴 여부만 남깁니다. 프롬프트, 답변, 오류 본문, 대화 ID는 저장하지 않습니다.

모델 호출은 한 입력에서 여러 번 일어날 수 있습니다. `Stop`이 오면 답변이나 대화 ID가 없어도 종료 신호로 처리합니다. 사유를 알 수 없으면 `UNKNOWN`을 남깁니다. `fullyIdle: false`이면 백그라운드 작업이 남아 있을 수 있습니다. 관찰기는 실행을 막거나 재개를 요청하지 않습니다.

## 갱신과 제거

`project update` 또는 `project install`은 관리 파일을 갱신하고 선택한 호스트의 새 파일 목록에서 빠진 미편집 경로를 정리합니다. `project repair`는 누락된 관리 파일을 복구합니다. 설치기는 사용자 편집을 보존하고 소유권 충돌을 보고합니다. 보존 패키지가 불완전하거나 다이제스트가 다르면 패키지를 복원한 뒤 재시도하세요. 목록에 있는 파일이 디스크에서 사라졌다는 이유로 프로젝트 사본을 삭제하지 않습니다.

~~~sh
~/.ghost-alice/bin/ghost-alice project update aside antigravity --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project repair aside antigravity --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project uninstall aside --project "path/to/project"
~/.ghost-alice/bin/ghost-alice project uninstall antigravity --project "path/to/project"
~~~

한 앱을 제거해도 다른 앱이 쓰는 공통 파일은 남습니다. 마지막 앱을 제거할 때 설치기가 관리 블록과 소유한 파일을 정리합니다. 프로젝트의 다른 지침과 다른 훅 항목은 유지합니다.

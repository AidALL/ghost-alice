# 모든 프로젝트에서 Aside와 Antigravity 사용하기

[English](../../reference/project-adapters.md) · [설치 안내](../getting-started/installation.md)

Windows에서는 `install.cmd`를 열고, macOS와 Linux에서는 `bash install.sh`를 한 번 실행하세요. 설치기가 기존 사용자 프로필을 찾아 `~/.ghost-alice/adapters/`에 공통 지침과 Core 스킬을 설치합니다. 기존 프로젝트와 새 프로젝트 모두 따로 설정할 필요가 없습니다. 프로젝트 폴더와 앱 실행 파일은 변경하지 않습니다.

## 자동으로 실행되는 기능

- **Aside**의 각 숫자 프로필에서 `~/.aside/u/N/AGENTS.md`에 관리 블록을 추가하고 `skills/ghost-alice/`에 스킬을 설치합니다. 설치 직후와 로그인 때 로컬 기록기가 실행됩니다. 기록기는 `state.db`를 읽기 전용으로 열고, 실행 이후에 새로 생긴 일반 작업의 입력과 최종 텍스트 답변을 로컬 Core 원장에 저장합니다. 각 프로젝트와 독립 작업을 지원합니다. 시작 전에 있던 작업, 비공개·임시·분리·분기 작업과 자동화 작업은 제외합니다.
- **Antigravity**에는 `~/.gemini/config/` 아래에 규칙과 스킬, 사용자 훅 세 개를 설치합니다. 훅은 대화 ID와 앱의 대화 기록을 대조합니다. 기존 프로젝트 훅과 전역 훅이 같은 턴을 보내도 한 번만 기록합니다. 다른 훅과 신뢰 설정은 유지합니다.

## 앱 업데이트 후 점검

Aside 기록기는 조회할 때마다 데이터베이스 연결을 닫고 파일이 잠기거나 교체되면 다시 엽니다. 앱 업데이트로 사용자 설정이 초기화되거나 데이터베이스 형식이 달라질 수 있습니다. 파일이 사라지면 기본 설치를 다시 실행하세요. 다른 지침을 보존하고 사용자가 편집한 관리 파일은 덮어쓰지 않습니다. 설치기의 `--doctor`로 파일과 데이터베이스 형식을 점검할 수 있습니다. 형식이 호환되지 않으면 기록기를 갱신해야 합니다. 파일 점검만으로는 앱이 지침을 읽었는지 확인할 수 없습니다.

전체 제거 시 관리 중인 기록기를 중지하고 로그인 항목, 전역 훅과 관리 파일을 제거합니다. 원장과 이전에 별도로 설치한 프로젝트 설정은 남습니다.

## 특정 프로젝트에만 설치하는 선택 사항

이하 내용은 별도 프로젝트 설치기와 그 기록 옵션에 관한 안내입니다. 기본 설치를 마쳤다면 건너뛰세요.

Git과 Python 3.11 이상이 필요합니다. 이 명령이 있는 Ghost-ALICE Git 작업 폴더에서 실행하세요. `path/to/project`를 앱에서 여는 기존 프로젝트 폴더 경로로 바꾸세요. 한 앱만 사용한다면 명령에 그 앱의 이름만 남기세요.

~~~sh
python -B scripts/project_adapters.py install aside antigravity --project "path/to/project"
python -B scripts/project_adapters.py doctor aside antigravity --project "path/to/project"
~~~

설치기는 프로젝트 루트의 `AGENTS.md`에 선택한 앱의 관리 블록을 넣고 공통 계약을 `.agents/ghost-alice/common-governance.md`에 복사합니다. 두 앱은 `.agents/skills/` 아래의 Core 스킬과 지원 코드를 공유합니다. 전역 설치와 앱 실행 상태는 건드리지 않습니다. 다른 앱도 같은 프로젝트의 스킬을 발견할 수 있습니다.

## 앱에서 확인하기

- [Aside 프로젝트](https://docs.aside.com/help/how-aside-works)에서 프로젝트 폴더를 열고 새 작업에 공통 계약의 경로와 `task-router`의 첫 제목을 물어 원본과 대조하세요. 자동으로 나타나지 않는 스킬은 지침에 따라 `.agents/skills/<name>/SKILL.md`에서 직접 읽습니다. 적용 범위는 해당 프로젝트입니다.
- [Antigravity](https://antigravity.google/docs/customization-discovery/)에서는 같은 폴더를 작업공간 루트로 열고 새 대화에서 확인하세요. 제한 모드에서는 프로젝트 훅이 차단될 수 있습니다. 설치기는 신뢰 설정을 바꾸지 않습니다.

`doctor`는 설치 파일과 소스를 비교하고 관찰 파일이 있으면 이벤트 이름을 표시합니다. 새 대화에서 앱의 실제 동작을 별도로 확인하세요.

## Aside 입력과 답변 기록

어댑터를 설치한 프로젝트 폴더에서 실행하세요. `0`은 `~/.aside/u/` 아래의 로컬 프로필 번호로, `TASK_ID`는 첫 명령이 표시한 작업 ID로 바꾸세요. 두 번째 명령은 선택한 작업에서 완료된 텍스트 요청과 답변을 설정된 Core 원장에 저장합니다. `--watch`를 추가하면 Ctrl+C를 누를 때까지 해당 작업을 확인합니다. 설치만 하면 기록은 시작되지 않습니다.

~~~sh
python -B .agents/ghost-alice/aside_sync.py --profile 0 --list
python -B .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID
~~~

아래 첫 명령은 10분 동안 0.5초마다 데이터베이스 변경을 확인합니다. 시작할 때 이미 있던 작업은 제외하고 이 프로젝트에서 새로 생긴 작업을 따라갑니다. 삭제된 행의 번호를 데이터베이스가 재사용하면 새 작업을 놓칠 수 있습니다. 두 번째 명령은 지정한 작업에서 진행 중인 입력이 한 건으로 확인될 때만 영수증을 반환합니다. 앱이 응답 전에 입력을 공개하면 감시 중에 먼저 기록합니다. 작업이 중단되면 입력만 남을 수 있습니다.

~~~sh
python -B .agents/ghost-alice/aside_sync.py --profile 0 --watch-project --watch-seconds 600
python -B .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID --receipt
python -B .agents/ghost-alice/aside_sync.py --profile 0 --session-id TASK_ID --watch --watch-seconds 180 --exchange
~~~

세 번째 명령은 프로젝트 파일 도구를 사용할 수 있을 때 한 턴의 등록 정보를 주고받습니다. 운영자가 해당 작업의 정확한 ID와 명령이 출력한 새 폴더 이름을 모델에 전달합니다. 모델은 `receipt.json`의 ID를 확인하고 프로젝트 지침에 따라 `selection.json`에 여섯 문자열을 작성합니다. 이 방식은 경계 계약이 있는 일반 실행 작업 하나와 사용자 기준 하나를 선택하고 남은 작업이 없다고 선언합니다. Core가 입력 ID와 원장 버전을 확인해 해석과 경로를 함께 등록하면 모델은 `result.json`에서 같은 입력과 `ready` 상태를 확인합니다. 프로젝트에 쓸 수 있는 다른 참여자도 선택을 제출할 수 있으므로 신뢰하는 참여자만 있는 프로젝트에서 폴더를 비공개로 유지하세요. 턴 종료나 시간 초과로 교환이 끝나도 파일은 남습니다.

~~~text
receipt.json → selection.json → result.json
~~~

어댑터는 Aside의 로컬 `state.db`를 읽기 전용으로 열어 프로젝트 폴더와 작업 디렉터리를 대조합니다. 작업 페이지에서 시작한 분기 없는 사용자 작업 중 턴마다 사용자 메시지 하나와 최종 텍스트 답변 하나가 있는 경우를 지원합니다. 비공개·임시 작업과 프로젝트에서 분리한 작업은 제외합니다. 중단·재개·추가 지시·미완료 또는 지원하지 않는 형식의 턴은 `skipped`에 집계합니다. 앱의 저장 형식이 바뀌면 어댑터도 수정해야 할 수 있습니다. 재실행해도 기존 키를 유지하고 ID가 충돌하면 이번 저장 전체를 취소합니다.

UTF-8이 손상됐거나 JSON 키가 중복된 턴은 건너뜁니다. Core는 원래 작업 ID를 유지하고 로컬 프로필 번호를 `source_profile`에 저장합니다. 같은 작업 ID로 가져온 기존 기록의 프로필이 다르거나 확인되지 않으면 새 턴을 추가하지 않고 중단합니다. 작업 ID가 겹치는 프로필은 서로 다른 원장 폴더를 사용하세요.

사용자 역할은 Aside의 입력 경로를 뜻합니다. 다른 앱이 붙여 넣은 문구와 사람이 쓴 문구를 구별할 수 없습니다. 앱에서 관측한 관계는 `host-turn`, 모델이 같은 입력을 답변 대상으로 지정한 경우는 `explicit`으로 표시합니다. 어느 쪽도 사람의 승인 권한을 부여하지 않습니다. 조회할 때는 `GHOST_ALICE_PLATFORM=aside`, `GHOST_ALICE_SESSION_ID`에 정확한 작업 ID, `GHOST_ALICE_SESSION_INTENT_ROOT`에 원장 폴더의 절대 경로를 설정한 뒤 `.agents/skills/_shared/completion_assessment.py trace-replies`를 실행하세요. 프로젝트 어댑터를 삭제해도 원장은 남습니다.

## Antigravity 입력과 답변 기록

입력 기록은 기본적으로 꺼져 있습니다. 첫 명령으로 켜고 두 번째 명령으로 끕니다. 옵션을 생략하면 기존 설정을 유지합니다. 이벤트 관찰과 별도로 설정할 수 있습니다.

~~~sh
python -B scripts/project_adapters.py install antigravity --intent --project "path/to/project"
python -B scripts/project_adapters.py install antigravity --no-intent --project "path/to/project"
~~~

[Antigravity 훅](https://antigravity.google/docs/hooks/)은 세션 ID와 작업공간을 프로젝트 어댑터에 전달합니다. 세션이 시작되면 어댑터가 Core에 세션 정보를 요청합니다. 모델 호출 전에는 앱이 보낸 입력과 해당 대화의 로컬 기록에서 확인한 마지막 사용자 입력을 대조합니다. Core는 두 내용이 일치할 때 입력 원문을 설정된 의도 원장에 저장합니다. 한 입력에서 모델이 여러 번 호출돼도 한 건만 기록합니다. 같은 문장을 다시 보내면 별도 입력으로 기록합니다. 근거가 없거나 잘렸거나 일치하지 않으면 저장하지 않습니다. 의도를 기록하기 전에 세션 정보와 원장의 최신 입력을 확인하세요. 어댑터를 끄거나 제거해도 원장은 유지됩니다.

정상 종료를 알리는 Stop에서 앱이 유휴 상태이면 마지막 모델 답변을 기록합니다. 다음 사용자 입력이 들어오면 대화 기록에서 이전 최종 답변을 복구할 수 있습니다. 이 경우 과거의 종료 사유는 확인할 수 없습니다. 중간 도구 호출이나 불완전한 기록, 일치하지 않는 입력은 답변 연결의 근거로 쓰지 않습니다.

어댑터는 현재 대화의 로그 폴더에서 훅의 `transcriptPath`가 지정한 파일만 읽습니다. `transcript.jsonl`과 `transcript_full.jsonl`을 모두 지원합니다. 지정된 파일이 불완전해도 다른 파일로 대체하지 않습니다. 축약 로그에서 잘린 긴 요청이 전체 로그에는 온전히 남을 수 있습니다.

## Antigravity 이벤트 관찰

처음 설치할 때 관찰은 꺼져 있습니다. 아래 첫 명령으로 켜고 둘째 명령으로 끕니다. 옵션을 생략하면 기존 설정을 유지합니다.

~~~sh
python -B scripts/project_adapters.py install antigravity --observe --project "path/to/project"
python -B scripts/project_adapters.py install antigravity --no-observe --project "path/to/project"
~~~

관찰을 켜면 설치기가 `.agents/hooks.json`에 `ghost-alice` 항목을 추가합니다. 실행 명령에 로컬 Python과 프로젝트의 절대 경로가 들어갑니다. 이동 후에는 설치 명령을 다시 실행하세요. 공유 저장소에 올리기 전에 로컬 경로와 관찰 파일을 확인하세요.

[Antigravity 훅](https://antigravity.google/docs/hooks/)은 세션 시작, 모델 호출 전후, 도구 실행 전후, 실행 루프 종료를 알립니다. 관찰기는 `.agents/ghost-alice/observations/`에 종류별 최신 샘플 하나씩만 저장합니다. 이벤트 종류, 제공된 호출 번호, 정해진 종료 사유 및 전체 유휴 여부만 남깁니다. 프롬프트, 답변, 오류 본문, 대화 ID는 저장하지 않습니다.

모델 호출은 한 입력에서 여러 번 일어날 수 있습니다. `Stop`이 오면 답변이나 대화 ID가 없어도 종료 신호로 처리합니다. 사유를 알 수 없으면 `UNKNOWN`을 남깁니다. `fullyIdle: false`이면 백그라운드 작업이 남아 있을 수 있습니다. 관찰기는 실행을 막거나 재개를 요청하지 않습니다.

## 갱신과 제거

같은 소스에서 `install`을 다시 실행하면 변경된 파일을 갱신합니다. 관리 중인 파일이 수정됐거나 새 파일이 다른 소유자의 파일과 충돌하면 쓰기 전에 해당 경로를 보고합니다. 기존 변경을 따로 보존하고 설치 당시 파일과 비교하세요. 새 버전이 예전 관리 경로를 더 이상 포함하지 않으면 이전 소스에서 제거한 뒤 새 버전으로 설치하세요.

~~~sh
python -B scripts/project_adapters.py uninstall aside --project "path/to/project"
python -B scripts/project_adapters.py uninstall antigravity --project "path/to/project"
~~~

한 앱을 제거해도 다른 앱이 쓰는 공통 파일은 남습니다. 마지막 앱을 제거할 때 설치기가 관리 블록과 소유한 파일을 정리합니다. 프로젝트의 다른 지침과 다른 훅 항목은 유지합니다.

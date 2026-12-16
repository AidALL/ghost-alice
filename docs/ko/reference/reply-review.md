# 답변 제출과 사후 검토

[🇺🇸 English](../../reference/reply-review.md) | [🇰🇷 한국어](./reply-review.md)

[문서 목록](../README.md) · [전체 구조](../../../architecture_ko.md#근거와-네이티브-표시) · [세션 규칙](../policies/session-gate-matrix.md) · [판정 상태](../policies/tool-output-semantics.md)

응답 모델은 최종 답변을 호스트에 한 번 제출합니다. 호스트는 답변을 표시하고, Stop 이벤트에 답변을 포함할 때 Core에 같은 본문을 전달합니다. 사후 검토가 필요하면 검토 권한을 받은 모델이 저장된 답변을 키로 조회합니다.

## Core는 답변을 어떤 입력에 연결하나요?

아래 그림은 응답 모델이 답변할 입력을 지정하고 작업 선택을 등록한 경우를 보여 줍니다. 호스트가 세션 식별자와 답변 본문을 보내고 Core가 원장에 기록할 수 있다고 가정합니다.

~~~mermaid
sequenceDiagram
    participant M as 응답 모델
    participant H as 호스트
    participant U as 사용자
    participant C as Core
    participant L as 원장
    M->>C: 답변할 입력을 지정하고 작업 선택 등록
    C->>L: 입력별 작업 선택과 후속 결정 기록
    M->>H: 최종 답변 한 번 제출
    H->>U: 답변 표시
    H->>C: Stop으로 본문 전달, 턴 식별자가 있으면 함께 전달
    C->>L: 모델이 지정한 입력과 작업 선택 조회
    L-->>C: 해당 입력의 턴 정보와 등록 내역
    C->>C: 입력과 작업 선택을 각각 확인
    alt 입력을 확인한 경우
        C->>L: 새 키로 본문을 입력에 연결하고 유효한 선택만 기록
    else 입력을 확인할 수 없는 경우
        C->>L: 새 키로 본문만 기록
    end
    C-->>H: 안내할 내용이 있고 표시가 허용될 때만 별도 안내 전달
~~~

- **입력 연결.** Core는 Stop과 지정한 입력의 턴 식별자가 일치하는지 확인합니다. 양쪽 모두 식별자가 없으면 지정한 입력이 마지막으로 받은 입력이어야 합니다. 모델이 입력을 지정하지 않았거나 Core가 그 입력을 확인할 수 없으면 Core는 본문만 저장합니다. 이때 Core는 다른 입력을 대신 찾지 않습니다.
- **작업 선택.** Core는 해당 입력에 유효한 작업 선택이 있을 때만 등록 순번과 당시 해석을 답변에 연결합니다. Stop 처리기는 이 등록에 선언된 후속 작업만 안내에 사용합니다.
- **답변 기록.** Core는 호스트가 지정한 세션에 답변을 저장합니다. 본문이 없으면 Core는 대화 파일에서 답변을 찾지 않습니다. 같은 문장이라도 Core는 Stop에서 받은 답변마다 별도의 `reply_key`를 부여합니다.

Stop 처리기는 완료 보고의 형식 오류, 미해결 기준, 선언된 후속 작업 등을 안내합니다. 훅 실행기는 표시가 허용된 안내를 호스트에 전달합니다. 이 안내는 답변을 바꾸거나 재작성을 요청하지 않습니다. 안내가 없어도 답변 내용의 정확성을 보증하지 않습니다.

[Stop 처리기](https://github.com/AidALL/ghost-alice/blob/main/_shared/stop_notice.py)의 `build_stop_notice`는 [`assess_stop`](https://github.com/AidALL/ghost-alice/blob/main/_shared/native_completion.py)으로 입력과 보고 형식을 확인하고 [`record_reply_text`](https://github.com/AidALL/ghost-alice/blob/main/session-intent-analyzer/scripts/session_intent_ledger.py)에 저장을 요청합니다.

## 검토 모델은 어떤 답변을 어떻게 판정하나요?

사용자나 프로젝트가 사후 검토를 요구하면 권한을 받은 검토 모델이 대상 답변의 `reply_key`를 지정합니다. 키를 모르면 해당 입력에 연결된 키 목록을 요청합니다. 입력에 연결되지 않은 답변은 이 목록에 없습니다. 문장이 같다는 이유로 다른 답변을 고르지 않습니다.

~~~mermaid
sequenceDiagram
    participant R as 검토 모델
    participant C as Core
    participant L as 원장
    R->>C: 답변 키로 조회 요청, 본문 포함 여부 지정
    C->>L: 당시 해석과 작업 선택, 기존 판정, 요청한 본문 조회
    L-->>C: 해당 키의 기록 반환
    C-->>R: 조회 결과와 기존 판정의 종합 상태 반환
    Note over R,C: 기존 판정 확인만 요청받았다면 조회로 종료
    R->>C: 새 검토에 쓸 주장과 원본 근거 지정
    alt 당시 작업 선택을 확인할 수 없는 경우
        C-->>R: 검토 준비 거절
    else 답변과 당시 작업 선택의 연결을 확인한 경우
        C->>L: 주장과 근거를 답변 키에 연결해 기록
        C-->>R: 검토 후보 참조 반환
        R->>R: 각 주장을 근거와 대조하고 답변 전체를 판단
        R->>C: 후보 참조와 주장별 판정 및 전체 판정 제출
        C->>C: 답변, 작업 선택, 근거의 참조 확인
        C->>L: 해당 답변 키에 판정 기록
        C-->>R: 이번 검토의 판정 참조와 상태 반환
    end
~~~

**조회와 검토 준비는 별개입니다.** 검토 모델이 정확한 답변 전문을 이미 갖고 있으면 `--without-text`로 본문만 제외하고 조회합니다. 본문만 저장된 경우에도 키를 알면 읽을 수 있지만, 당시 작업 선택을 확인할 수 없으면 Core는 새 검토 준비를 거절합니다.

새 검토에서 검토 모델은 일반 답변의 문자 구간이나 완료 보고에 명시된 기준으로 주장을 구분합니다. 각 주장을 원본 근거와 대조하고, 답변 전체가 제출 당시의 목적·제약·수락 기준에 맞는지 판단합니다. 응답 모델의 해석이 사용자 지시와 맞는지 확인해야 하고 원문이 없을 때만 해당 입력을 조회합니다.

Core는 새 지지 판정을 기록할 때 인용한 파일의 바이트 길이와 지문을 검토 준비 시점의 기록과 대조합니다. 근거가 주장을 뒷받침하는지는 검토 모델이 판단합니다. 나중에 파일을 삭제해도 기록한 판정은 남습니다. 한 답변에서 같은 주장에 대한 판정이나 답변 전체에 대한 판정이 지지와 기각으로 갈리면 Core는 조회 시 종합 상태로 `conflict`를 반환합니다. 다른 키의 답변에는 판정을 옮기지 않습니다.

[검토 코드](https://github.com/AidALL/ghost-alice/blob/main/_shared/completion_assessment.py)의 `read_reply`, `prepare_reply_review`, `record_response_review`가 각각 조회, 준비, 기록을 맡습니다. 권한과 명령은 [답변 검토 절차](https://github.com/AidALL/ghost-alice/blob/main/coding-convention/verification-before-completion/references/response-review.md#prepare-and-record-the-response-review)에서 확인할 수 있습니다.

# NPC Simulator v2 설계: 실무 투입 가능한 NPC 파이프라인

- 상태: **v0.4** (사용자 결정 D1~D4 확정, 2차 리서치 반영, 1단계 구현 작업 목록 추가: 6절)
- 기준 코드: `claude/project-evaluation-bfa680` (PR #1, 머지 커밋 `5b5b4fe`)
- 작성: 설계 담당 세션
- 범위: 아키텍처, 반복 편집 흐름과 API, export 형식, 단계별 로드맵

> `[R-n]` 표시는 리서치 결과에 근거한 결정입니다(부록 B). 그중 **미확인**으로 남은 항목은 PoC나 후속 조사를 거쳐 확정합니다.

---

## 0. 요약

| 항목 | v1 (현재) | v2 (제안) |
|---|---|---|
| Unity 코드 | NPC마다 LLM이 C#을 새로 생성 | **고정 Unity 런타임 패키지** 1개 + NPC는 **데이터만** 생성 |
| 컴파일 보장 | 정규식 검사, 보장 없음 | 런타임은 CI에서 Unity로 컴파일·테스트, 생성물은 데이터라 컴파일 대상이 아님 |
| NPC 간 일관성 | 없음 (NPC마다 클래스·API가 다름) | 프로젝트 단위 **World Spec**(상태 어휘, 변수, 팩션)을 모든 NPC가 공유 |
| 수정 | 전체 재생성 | 노드 단위 편집과 **범위를 정한 부분 재생성**, 버전 관리 |
| 검증 | LLM이 지어낸 `runtime_simulation_sandbox` | **결정적 그래프 검증 + 시뮬레이터**(도달 가능성, 막다른 길, 조건 변수) |
| LLM 출력 강제 | 프롬프트 계약만 사용(`nodes`가 동적 키 dict라 `response_schema`를 못 씀) | `nodes`를 **배열 `[{id, ...}]`**로 바꾸고 `response_schema`로 강제 |
| export | JSON 번들 1개 | Unity zip(데이터 .json, 선택적 상수 .cs, README) + **Yarn Spinner(.yarn) 1순위 어댑터** |
| 인프라 | 인메모리 job, 인증 없음 | DB + 작업 큐, 워크스페이스 API 키 인증 |

핵심 결정: **LLM은 C#을 쓰지 않는다. LLM은 스키마가 정해진 데이터만 쓰고, 코드는 사람이 관리하는 런타임과 결정적 템플릿이 만든다.**

---

## 1. 권장 아키텍처

### 1.1 선택지 비교

| | A. 현재 방식 (NPC별 LLM C#) | B. 고정 런타임 + 생성 데이터 (**권장**) | C. 외부 대화 엔진 (Yarn Spinner/Ink) 에 위임 |
|---|---|---|---|
| 컴파일 보장 | 없음. NPC마다 검증해야 함 | 런타임은 한 번 검증. 데이터는 스키마로 검증 | 엔진 컴파일러가 보장 |
| 일관성 | NPC마다 API가 다름 | 모든 NPC가 같은 컴포넌트·API | 엔진 규약을 따름 |
| 게임 쪽 통합 | 매번 다른 클래스에 연결 | `NpcController` 하나에 데이터 에셋만 교체 | 엔진 사용법 학습이 필요 |
| 상태(FSM) 표현 | 코드에 하드코딩 | 데이터(상태 목록, 전이 규칙) | 대화는 강하지만 NPC 상태 FSM은 직접 만들어야 함 |
| 부분 수정 | 코드 전체 재생성 | 데이터 필드 수정, 재임포트 | 스크립트 텍스트 수정 |
| LLM 비용 | 코드 생성과 self-healing 반복으로 큼 | 데이터 생성만 해서 작음 | 스크립트 생성만 해서 작음 |
| 우리 제품의 차별점 | "코드를 써 준다"뿐 | 설계부터 검증, 편집, 임포트까지 이어지는 워크플로 | 엔진에 종속됨 |

**결정: B를 기본으로 하고, C는 export 어댑터로 지원한다(Yarn Spinner 1순위).** `[R-1]`
- 근거: LLM이 생성한 Unity C#이 주로 실패하는 원인은 존재하지 않는 API를 지어내는 것(API 환각)과 통합 실패라는 연구가 있다(부록 B). B는 이 두 원인을 구조적으로 없앤다. 단, A와 B를 직접 비교한 벤치마크는 찾지 못했다. 그래서 1단계 완료 기준에 우리 데이터로 측정하는 항목을 넣었다.
- 이미 Yarn Spinner를 쓰거나 쓸 의향이 있는 팀은 `.yarn` export로 대화를 Yarn 런타임에서 돌리고, NPC 프로필과 수치는 JSON(ScriptableObject 호환)으로 함께 받는다.
- 그 밖의 팀은 우리 런타임 패키지를 쓴다.
- A는 v2에서 제거한다. 커스텀 동작 스텁만 결정적 템플릿으로 생성한다(1.4).
- 검토한 중간안: C#을 LLM으로 **오프라인 생성**하고, 사람이 검토하고 컴파일 검증한 다음 커밋하는 방식. 런타임 패키지 자체를 개발할 때 개발 보조로만 쓰고, 최종 사용자 생성 흐름에는 넣지 않는다.

트레이드오프:
- 런타임 패키지를 직접 유지보수해야 한다(Unity 버전 호환, 패키지 버전 관리).
- 표현력이 런타임 기능 범위로 제한된다. 대신 확장 지점(조건 평가기와 액션 핸들러 인터페이스)을 둬서 게임 고유 로직은 사용자 코드로 연결한다.
- Yarn 경로와 자체 런타임 경로 두 가지를 지원하는 비용이 든다. 대신 **원본(single source of truth)은 항상 우리 v2 JSON 문서**로 두고, Yarn은 그 문서에서 단방향으로 변환한다. Yarn을 원본으로 삼지 않는 이유는 노드·옵션 단위 안정 ID, 부분 재생성 잠금, 타입 있는 조건 검증을 구조화된 JSON에서 하는 편이 훨씬 단순하기 때문이다.

### 1.2 전체 구조

```text
                       ┌─────────────────────────── 서버 (Cloud Run) ───────────────────────────┐
Browser / Unity Editor │  FastAPI  ──►  DB (projects, npcs, revisions, jobs)                     │
  ─ 인증된 API 호출 ─► │     │                                                                   │
                       │     └─► 작업 큐 ─► Worker                                               │
                       │                   ├─ Generate  (LLM: blueprint 데이터 생성)              │
                       │                   ├─ Regenerate(LLM: 범위 지정 부분 재생성)              │
                       │                   ├─ Validate  (결정적: 스키마 + 그래프 + 시뮬레이션)    │
                       │                   └─ Export    (결정적: zip, Yarn, Ink 변환)             │
                       └─────────────────────────────────────────────────────────────────────────┘
                                                   │ zip
                                                   ▼
Unity 프로젝트:  com.npcsim.runtime (UPM 패키지, 고정 코드)
                 ├─ NpcDefinition (ScriptableObject)  ◄── JSON 임포터 (ScriptedImporter)
                 ├─ NpcController (MonoBehaviour: 상태 머신 + 대화 실행)
                 ├─ IConditionEvaluator / IActionHandler (게임 쪽 확장 지점)
                 └─ NpcSimVariables (World Spec 변수 저장소)
```

### 1.3 데이터 모델 (v2 스키마)

v1 `NpcBlueprint`에서 바뀌는 점:

1. **World Spec (프로젝트 단위, 신규).** 모든 NPC가 공유한다.
   ```json
   {
     "schema_version": "2.0",
     "project_id": "prj_...",
     "states": ["Idle", "Guarded", "Trusting", "Hostile"],
     "variables": [
       {"key": "player.reputation", "type": "int", "default": 0},
       {"key": "quest.incinerator_key", "type": "bool", "default": false}
     ],
     "factions": ["scavengers", "authority"],
     "actions": ["give_item", "start_quest", "set_variable"]
   }
   ```
2. **조건은 자유 dict가 아니라 타입이 있는 식으로 바꾼다.**
   - `required_conditions: {}`를 `conditions: [{"var": "player.reputation", "op": ">=", "value": 10}]`로 바꾼다.
   - `op`는 `== != > >= < <=`로 제한하고, 여러 조건은 AND로 묶는다. OR가 필요하면 옵션을 나눈다.
   - `var`는 World Spec에 선언된 키여야 한다(검증 대상).
3. **옵션에 효과를 추가한다.** `anyOf`를 피하려고 액션마다 다른 `args` 대신 **평평한 단일 객체**를 쓴다: `effects: [{"action": "set_variable", "key": "player.reputation", "value": "5"}, {"action": "set_state", "state": "Trusting"}]`. `action`은 enum이고 `key`, `value`, `state`, `item_id`는 모두 선택 필드다. 액션마다 필요한 필드는 서버가 검증한다. 조건의 `value`도 같은 이유로 문자열로 받고, 서버가 변수 타입에 맞게 변환한다.
4. **상태 전이를 명시한다.** 현재는 상태가 노드의 `state_context`에서 암묵적으로 정해진다. v2에서는 `set_state` 효과로 명시하고, 노드의 `state_context`는 "이 노드가 이 상태에서만 열린다"는 진입 조건으로 쓴다.
5. **ID를 안정적으로 유지한다.** 노드 ID는 생성 후 바뀌지 않는다. 부분 재생성과 diff의 기준이 된다.
5-1. **`nodes`를 dict에서 배열로 바꾼다.** `[R-4]`
   - v1: `"nodes": {"root": {...}, "node_2": {...}}`. 지금은 `response_schema` 없이 프롬프트 계약에만 의존한다(`design_agent.py`는 `response_mime_type`만 씀).
   - v2: `"nodes": [{"id": "root", ...}, {"id": "node_2", ...}]`, 옵션도 `[{"id": "opt_1", ...}]`
   - 결정: **LLM 출력 스키마와 저장 문서 모두 배열 형식**으로 통일한다. 서버는 `id` 중복을 오류로 처리하고, 내부 계산에서만 dict 인덱스를 만든다.
   - 2차 리서치 결과, 공식 문서는 `additionalProperties`를 지원 목록에 올려 두었다. 1차 때 들은 "동적 키 맵은 거부된다"는 보고와 어긋난다. 그래도 배열을 유지하는 이유:
     ① 기본 모델 `gemini-3.5-flash-lite`에서 `generateContent` + `response_schema`가 실제로 동작하는지는 T0 38회 실측(2026-12-03, `docs/poc/gemini-schema.md`)에서 확인했다: 38/38 HTTP 200, 400 0건, 파싱·문서 유효 37/38(나머지 1건은 `max_output_tokens=512`에서 `MAX_TOKENS`로 잘린 출력).
     ② ~~`maxItems`/`minItems`는 강제되므로 노드·옵션 수 상한을 스키마로 걸 수 있다.~~ **(철회, 2026-12-03)** T0 부분 실측에서 `gemini-3.5-flash-lite`는 스키마에 `maxItems`가 하나라도 있으면 400("constraint가 너무 많음")을 냈다(6절 T0 부분 실측). 배열을 유지하는 이유는 ①③④로 충분하다.
     ③ 순서가 보존되어 편집 연산과 diff가 `id` 기준으로 단순해진다.
     ④ 옵션과 노드가 같은 표현 방식(배열 + `id`)을 쓴다.
   - 스키마 작성 규칙(공식 지원 범위 + T0 부분 실측 기준, **2026-12-03 개정**):
     - 쓴다: `enum`(상태, 변수 키, 연산자, 액션 ID는 World Spec 값으로 enum을 만든다), 최상위 `nodes`의 `minItems: 1`, `minimum`/`maximum`
     - **쓰지 않는다: `maxItems`**(모든 배열). 기본 모델이 거부한다. 개수 상한은 아래 "개수 상한 처리"로 지킨다.
     - **무시되므로 서버에서 검증한다:** `minLength`/`maxLength`, `uniqueItems`(id 고유성), `min/maxProperties`, `contains`. 기준 코드 `schemas.py`의 Pydantic 길이 제한(`max_length`)을 그대로 이어받는다.
     - **피한다:** `anyOf`(분기 수만큼 복잡도가 곱해짐), 깊은 중첩(400 INVALID_ARGUMENT, 상한 미공개)
   - **개수 상한 처리 (결정, 2026-12-03).** 상한이 두 종류라는 점이 중요하다.
     - **생성 예산:** 한 번 생성할 때 원하는 크기다. `gemini_schema.py`의 `DEFAULT_MAX_NODES=12`, 선택지 4, 조건 3, 효과 4, 태그 8. 지금까지 `maxItems`로만 지켰다.
     - **문서 상한:** 저장할 수 있는 최대 크기다. `NpcDocument`의 노드 500, 선택지 100, 조건 20, 효과 20, 태그 50. 서버 모델이 이미 강제한다.
     - 기존 서버 규칙은 문서 상한만 지킨다. 그래서 `maxItems`를 빼면 생성 예산을 지키는 장치가 없어진다. 다음 세 겹으로 지킨다.
       1. **프롬프트:** 생성 예산 수치를 지시문에 명시한다("노드는 최대 12개, 노드당 선택지 최대 4개 …"). 수치는 `gemini_schema.py`의 상수 하나에서 가져와 스키마 생성기와 프롬프트가 같은 값을 쓰게 한다.
       2. **생성 예산 검사(서버, 새 규칙, 소프트):** 생성 직후 개수를 센다. 예산을 넘어도 문서 상한 안이면 **받아들이고**, info `generation_budget_exceeded`와 metrics `budget_overrun`(어느 항목이 몇 개 넘었는지)을 남긴다. 재시도하지 않는 이유: 예산 초과는 비용·분량 문제일 뿐 문서가 틀린 것은 아니다. 재시도하면 호출이 늘어 1단계 기준 7(평균 호출 2회 이하)을 해친다. 대화 깊이는 이와 별개로 검증기의 `max_dialogue_depth` 검사(critical)가 계속 지킨다.
       3. **문서 상한(서버, 기존, 하드):** `NpcDocument` 검증 실패는 지금처럼 `previous_error`를 넣어 재시도한다.
     - **출력 크기 상한:** 생성 호출에 `max_output_tokens`를 설정해, 예산을 크게 넘는 출력이 비용을 키우지 못하게 한다. 출력 요금에 thinking 토큰이 포함되므로 이 값이 실제 비용 상한이 된다. **확정(T0 38회 실측, 2026-12-03): 기본값 `4096`, 최솟값 256.** 상한 없이 호출한 30회의 출력은 최대 1,333 토큰이고 `4096`은 그 3배 이상이다. 이 모델은 설정한 상한을 넘기지 않았고(`over_max_output_tokens=0`), `4096`·`1536`·`16384`에서는 6/6이 `STOP`과 `READY`, `512`에서는 2회 중 1회가 `MAX_TOKENS`로 잘렸다.
     - **예산 소프트 검사 유지(T0 확정):** 파싱된 37회 중 예산 초과는 0건이어서(재시도로 바꾸는 기준인 20%에 크게 못 미침) 소프트 검사를 재시도로 바꾸지 않는다. 운영 metrics에서 20% 이상이 되면 그때 소프트 검사를 재시도 1회로 바꾸는 것을 검토한다.
   - **enum 크기 위험 (T0 실측으로 확인, 2026-12-03).** 400의 원인이 제약 **개수**라면 enum 값도 같이 셀 가능성이 있었다. 최대 크기 World Spec(상태 50, 변수 200, 액션 100, 팩션 100 + 내장 액션 2 = enum 452개)을 강등 없이 6회 보냈고 **6/6 HTTP 200, 400 0건**이었다(`docs/poc/gemini-schema.md`). 거부 지점은 재지 않았으므로 수용 상한은 452 이상이라는 것만 안다.
     - 400이 나면 enum을 **큰 것부터** 일반 문자열로 바꾼다: 변수 키 → 팩션 → 액션 → 상태 순서다. 허용 값은 프롬프트에 나열하고, 참조 검사는 서버(`find_reference_problems`)가 이미 한다.
     - 이 강등은 스키마 생성기가 자동으로 한다. enum 값 총수 기준선을 넘으면 강등하고, 강등한 항목은 metrics에 남긴다. **기준선 `V2_SCHEMA_ENUM_BASELINE`은 `500`으로 확정했다(T0, 자리표시 `100`에서 상향).** 문서 상한 안의 World Spec(enum 452)은 강등 없이 enum을 유지하고, 기준선을 넘거나 환경 변수로 낮추면 강등한다.
     - 중첩 깊이 목표: 루트에서 리프까지 **4단계 이하**(`root → nodes[] → options[] → conditions[]/effects[]`의 원소 객체). T0 38회 실측에서 이 깊이의 스키마가 38/38 HTTP 200으로 수용되어 확정했다.
   - 서버 검증기가 계속 맡는 것: 링크 무결성, 상태 일치, 도달성, 순환, 깊이. 스키마로는 표현할 수 없다.
6. **로컬라이즈 키를 둔다.** `text`와 함께 `loc_key`(예: `npc.guard_kim.n_root`)를 결정적으로 부여해 Unity Localization이나 CSV export에 연결한다.
7. **`runtime_simulation_sandbox`는 제거한다.** LLM이 지어낸 대화 로그 대신, 서버가 그래프를 직접 실행하는 결정적 시뮬레이션(2.4)으로 바꾼다.
8. **`schema_version`을 모든 문서에 둔다.** 런타임 임포터는 지원하지 않는 버전을 명시적으로 거부한다.

#### 1.3.1 확정 계약 (T1 구현 `npcdoc/models.py`, `claude/v2-phase1` `dfffd7c` 기준)

구현 과정에서 정한 해석을 설계가 확인하고 확정한다. **필드 이름과 구조는 `npcdoc/models.py`를 기준으로 한다**(이 문서의 이전 예시와 다르면 모델이 맞다).

- **문서 구조:** `NpcDocument = {schema_version: "2.0", npc_id, profile, root_node, nodes[], ambient_lines[]}`. `root_node`와 `nodes`는 최상위에 두고 `dialogue{}`로 감싸지 않는다. LLM 스키마의 중첩도 한 단계 줄어든다.
- **내장 액션:** `set_variable`과 `set_state`는 항상 쓸 수 있다. 그 밖의 액션(`give_item`, `start_quest`, 프로젝트 고유 액션)은 `WorldSpec.actions`에 선언해야 한다. 런타임(T10)은 내장 액션 2개만 직접 구현하고, 나머지는 사용자의 `IActionHandler`가 처리한다.
- **액션별 필수 필드:** `set_variable(key, value)`, `set_state(state)`, `give_item(item_id)`, `start_quest(key)`. 프로젝트 고유 액션은 필수 필드가 없다.
- **`profile.initial_state`(선택):** 없으면 root 노드의 `state_context`를 쓴다. `state_context`는 진입 조건이므로 시뮬레이션과 런타임에 시작 상태가 필요하다.
  - 추가 규칙(T3): `initial_state`가 root의 `state_context`와 다르면 `StartDialogue()` 직후 root에 들어갈 수 없다. 이 경우 검증기는 **major**로 보고한다(대화 밖에서 상태를 바꾸는 게임도 있으므로 critical은 아님).
- **팩션:** `WorldSpec.factions`가 비어 있지 않으면 `profile.faction`은 그중 하나여야 한다.
- **식별자:**
  - 노드, 옵션, 앰비언트 대사, `npc_id`, `project_id`의 id는 `^[A-Za-z0-9_]{1,128}$`이다(점 없는 ASCII). 점은 `loc_key`의 구분자로 쓴다.
  - 변수 키는 점으로 네임스페이스를 둔 식별자다(`player.reputation`).
  - 변수 타입은 `int`, `float`, `bool`, `string`이다.
  - 숫자로 시작하는 id는 허용한다. C# 상수와 Yarn 노드 제목으로 바꿀 때 T4가 접두어를 붙인다.
- **끊긴 링크:** 모델 단계에서는 허용하고 검증기(T3)가 보고한다. `remove_node` 편집(2.2)을 한 다음에도 문서를 저장하고 고칠 수 있어야 하기 때문이다. 단, id 중복과 World Spec 참조 오류는 모델 단계에서 거부한다.

#### 1.3.2 확정 규칙 (T3/T4 구현, `claude/v2-phase1` `ae3b489` 기준)

- **상태 전이 규칙(`state_mismatch`):** 노드 N에 있을 때 NPC 상태는 항상 `N.state_context`다(진입 조건이므로). 선택지를 고른 뒤의 상태는 마지막 `set_state` 값이고, `set_state`가 없으면 `N.state_context` 그대로다(`validation.rules.state_after`). 이 상태가 다음 노드의 `state_context`와 다르면 그 선택지는 열릴 수 없으므로 **major**로 본다. 선택지에 프로젝트 고유 액션이 있으면 게임 코드가 상태를 바꿀 수 있으므로 경고(`state_depends_on_action`)만 한다. 경고는 감점이 없다. `give_item`과 `start_quest`는 프로젝트 고유 액션으로 치지 않는다(이름이 알려진 액션이라 상태를 바꾸지 않는다고 본다).
- **상태 전이 자동 보정(설계 추가):** 이 규칙을 LLM 출력 품질에만 맡기지 않는다.
  - 결정적 함수 `normalize_state_transitions(document)`를 둔다. 프로젝트 고유 액션이 없는 선택지 중 `state_after ≠ target.state_context`인 경우, 효과 맨 끝에 `set_state(target.state_context)`를 붙인다.
  - 붙인 위치는 info 항목(`auto_set_state`)으로 리포트에 남긴다.
  - 예외: 효과가 이미 모델 상한(20개)인 선택지에는 붙이지 않고 `state_mismatch`(major)로 남긴다. 실제로는 거의 없는 경우라 상한을 늘리지 않는다.
  - **적용하는 곳:** T2 생성 직후(검증 전), T5 v1 변환. v1은 노드에 들어가면 그 노드의 상태가 된다는 암묵적 전이였으므로, 이 보정이 v1 의미를 그대로 보존한다.
  - **적용하지 않는 곳:** 사용자 편집(`/edits`, 2단계). 사람이 고친 문서는 의도를 알 수 없으므로 major로 보고하고, 대시보드는 "set_state 추가" 빠른 수정 버튼을 제공한다.
  - T2 프롬프트는 여전히 "상태가 바뀌는 선택지에는 `set_state`를 넣어라"라고 지시한다. 보정은 안전망이고, 보정 건수는 프롬프트 품질 지표로 metrics에 기록한다.
- **심각도 등급** (점수 산식은 v1과 같음):
  - critical: 스키마, 참조, 끊긴 링크, 도달 불가, 순환, 깊이 초과
  - major: `is_end`가 아닌 막다른 노드, `is_end`인데 선택지가 있음, `root_never_opens`, `state_mismatch`, 모순되는 조건, `loc_key` 중복
  - minor: 긴 대사(기본 300자, 설정 가능)
  - 경고(warnings, 점수와 readiness에 영향 없음): `state_depends_on_action`
  - info(점수에 영향 없음): `auto_set_state`
- **ID·키 규칙:**
  - 노드와 옵션의 `loc_key`는 `npc.{npc_id}.{node_id}[.{option_id}]`이다.
  - **이미 있는 `loc_key`는 절대 바꾸지 않는다(확정).** 번역 연결이 끊기면 안 되기 때문이다. `assign_loc_keys`는 **비어 있는 키만** 채운다.
    - 채우는 시점: 리비전을 저장할 때(생성, 가져오기, 복원, 편집). 문서 자체가 키를 갖게 한다. export 때 채우는 것은 예전 데이터를 위한 대체 경로다.
    - 새로 만든 키가 이미 있는 키와 겹치면 `_2`, `_3`을 붙인다.
    - 원래 있던 키끼리 겹치면 고치지 않는다. 검증기의 `loc_key` 중복(major)으로 보고하고, CSV에는 처음 나온 행만 쓴 뒤 manifest의 `warnings`에 적는다.
    - **NPC끼리 겹치는 키(확정, `d22b694`):** 한 NPC의 검증 리포트로는 다른 NPC와 겹치는 키를 볼 수 없다. 그래서 export가 직접 찾는다.
      - export에 담기는 NPC끼리 `loc_key`가 겹치면, 겹치는 NPC 모두에 major `duplicate_loc_key`를 붙인다. 그 NPC들의 export 등급은 `NEEDS_REVIEW`가 되고, zip의 README에도 표시한다. CSV 경고와 manifest `warnings`도 그대로 낸다.
      - 키는 이 경우에도 바꾸지 않는다.
      - 이 판정은 export 시점에만 하므로 **대시보드의 NPC별 등급에는 반영되지 않는다**(남은 차이. 프로젝트 단위 검증이 생기면 맞춘다).
  - 앰비언트 대사의 `loc_key`는 `bark.{npc_id}.{line_id}`이다(`npc.*`와 겹치지 않게).
  - Yarn 노드 제목은 `npc_{npc_id}_{node_id}`이다. 3.2의 이전 예시 `npc_{id}`로는 NPC 간 root 제목이 겹친다.
  - C# 식별자는 ASCII만 쓰고, 한글 등 비ASCII 이름에는 해시 접미사를 붙인다. 해시는 **안정적인 해시(sha256 앞부분)**여야 한다. 실행마다 값이 바뀌는 Python 내장 `hash()`는 쓰면 안 된다.
  - **`#line` 태그의 점(.):** ysc로 아직 확인하지 못했다. 거부되면 `#line:` 뒤에 `loc_key`의 sha256 앞 12자리 hex를 쓴다. `loc_key`와 태그의 대응표는 export `manifest.json`에 넣는다. 점을 `_`로 바꾸는 방식은 쓰지 않는다. id에 `_`가 들어갈 수 있어서 `npc.a_b.c`와 `npc.a.b_c`가 충돌하기 때문이다.
- **시뮬레이션 범위와 상한:**
  - 조건에서 읽는 변수만 상태로 구분한다(상태 공간 축소).
  - `path_count`는 2^53−1에서 멈추고 `path_count_capped`를 표시한다.
  - 탐색 상한 10,000 상태, 선택지 평가 상한 100,000을 넘으면 `truncated: true`, `path_count: null`이다.
  - 실측(`d286739`, `WorldSpec.variable()` 색인 적용 후, 파싱과 전체 검사 포함):

    | 문서 | 크기 | 전체 상한 | 시뮬레이션 상한 1,000 |
    |---|---|---|---|
    | 노드 500 × 선택지 20 | 1.8MB | 0.4초 | 0.2초 |
    | 노드 500 × 선택지 100 | 약 12MB | 2.6초 | — |

    병목은 시뮬레이션이 아니라 변수 조회(선형 탐색)였다. 색인을 넣기 전에는 각각 1.2초, 8.7초였다.
  - 1단계(생성 job, `/validate`)는 시간 상한(240/300초) 안이라 문제없다.
  - 2단계 `/edits`의 "1초 안에 재검증" 목표: 동기 편집 경로는 그래프와 규칙 검사만 전부 돌리고, 시뮬레이션은 상한 1,000으로 돌린다. 전체 시뮬레이션은 export할 때와 백그라운드에서 한다.
  - **문서 크기 상한 2MB**(T8 저장 정책과 같음)를 두면 최악의 경우도 1.8MB급(0.2~0.4초)에 머물러 목표를 지킨다. 노드 500 × 선택지 100짜리 12MB 문서는 실제 NPC 대화에서 나올 일이 없는 크기라서 413으로 거부한다. 2단계 완료 기준의 "1초"는 "2MB 이하 문서"로 한정한다.

#### 1.3.3 v1 변환 규칙 (T5 구현 `npcdoc/convert_v1.py`, `claude/v2-phase1` `7441c30` 기준)

- **변환하지 못한 조건은 버리고 경고한다.** 조건을 버리면 잠겨 있던 선택지가 열리므로, 게임 로직이 하나라도 사라지면 `production_readiness`를 `READY`에서 `NEEDS_REVIEW`로 낮춘다. "항상 닫히는 임시 조건"으로 대신하는 방안은 World Spec에 지어낸 변수가 생기므로 쓰지 않는다.
  - **복합 조건은 보수적으로 판정한다(확정, `1eea0f1`):** 조건 문자열을 하나의 비교로 확실히 해석할 수 없으면 손실로 처리한다. 따옴표가 있는 문자열이나 `"rock and roll"`처럼 `and`/`or`가 들어간 평범한 값도 여기에 해당한다. 잘못 열린 선택지는 게임 로직 버그가 되고, 잘못 잡은 손실은 사람이 한 번 확인하면 끝나기 때문이다. 손실 메시지에는 "복합 조건인지 판단할 수 없음, 평범한 값이면 조건을 다시 넣거나 확인 처리"라는 안내를 넣어, 사용자가 오탐을 바로 알아볼 수 있게 한다.
  - **손실 기록 유지(설계 추가):** 조건이 사라진 문서는 다시 검증하면 그냥 `READY`로 나온다. 그래서 손실을 변환 응답에만 두지 않는다.
    - 가져오기로 만든 리비전 메타데이터에 `import_losses[]`(위치, 원래 조건, 사유)를 저장한다.
    - 그 리비전과 그 뒤 리비전의 검증 리포트에 `import_losses`를 붙이고, 남아 있는 동안 readiness를 최대 `NEEDS_REVIEW`로 제한한다.
    - 해당 선택지에 조건을 새로 넣거나 그 선택지를 지우면 손실 항목이 해소된다. 사용자가 "확인함"을 눌러도 해소된다(2단계 편집 연산 `ack_import_loss`). 1단계에는 해소 수단이 없으므로 리포트에 계속 남는다.
- **조건 해석 범위:**
  - 받아들이는 형식: `{"x": {"operator": ">=", "value": 50}}`, 연산자로 시작하는 문자열(`">= 10"`), `min`/`max` 키, 조건 문자열(`"rep >= 10"`)
  - 비교 방식 없이 숫자만 있으면 `==`로 읽고, ">=를 의도했는지 확인" 경고를 낸다. `min_x`/`max_x` 키는 `x >=`/`x <=`로 읽고 경고한다.
  - 변수 타입: 여러 타입으로 쓰인 변수는 `string`으로 둔다. 단, `int`와 `float`가 섞이면 `float`다. 기존 World Spec에 있는 변수는 그 타입을 유지한다. 그 타입으로 해석할 수 없는 값이나 맞지 않는 연산자(예: string에 `>=`)를 쓴 조건은 버리고 손실로 기록한다.
- **옛 형식의 종료(`next_node_id: ""`):** 상태마다 종료 노드를 추가한다(`v1_end`, 겹치면 `v1_end_{n}`). `state_context`가 진입 조건이므로 상태별로 따로 만든다. 텍스트는 자리 문구 "(대화 종료)"이고 경고를 낸다. 이 경우 깊이 검사 상한은 1 늘린다.
  - **자리 문구 lint(설계 추가):** 이 문구는 Unity에서 플레이어에게 그대로 보인다. 그래서 검증기 lint에 `placeholder_line`(minor)을 추가한다. 텍스트가 자리 문구와 같은 노드를 수정할 때까지 계속 보고한다.
- **구조 오류는 고치지 않는다:** 순환, 도달 불가, 선언되지 않은 상태, 끊긴 링크는 리포트만 낸다(`FAILED`). 기준 코드(`5b5b4fe`) 이후에 만든 v1 번들은 이미 이 규칙을 통과했으므로, 이 경우는 옛 번들에서만 생긴다.
- **기존 World Spec에 가져오기:**
  - 상태, 팩션, 변수는 덧붙이기만 하고 기존 변수 타입은 유지한다.
  - `factions`가 빈 목록이면 팩션을 추가하지 않는다. 추가하면 다른 NPC가 갑자기 팩션 제한을 받는다.
  - World Spec이 바뀌면 새 World Spec 리비전으로 저장하고, 같은 프로젝트의 다른 NPC를 다시 검증한다(2.5 `PUT world-spec`과 같은 경로). 덧붙이기만 하므로 다른 NPC가 새로 실패하는 일은 없어야 한다. 이를 테스트로 확인한다.

#### 1.3.4 런타임 진행 정책 (T10 구현, `claude/unity-runtime-5b0d17` `5de51df` 기준)

- **시작 불가:** 현재 상태에서 root 노드가 열리지 않으면 `StartDialogue()`는 경고만 남기고 대화를 시작하지 않는다. 검증기의 `root_never_opens`(major)와 짝을 이룬다. 게임 코드는 `CanStartDialogue`로 미리 확인할 수 있다.
- **진행 불가:** 액션 핸들러가 상태를 바꿔서 다음 노드에 들어갈 수 없게 되면, 경고를 남기고 대화를 끝낸다(`DialogueEnded` 발생). 검증기의 `state_depends_on_action` 경고와 짝을 이룬다.
- **설계 추가 제안(0.2, 호환 유지):** 이벤트 시그니처는 그대로 두고, 왜 끝났는지 알 수 있게 `LastEndReason` 속성(`Completed`, `EndedByCaller`, `Blocked`)을 둔다. 게임은 `Blocked`일 때 "말을 걸 수 없음" 같은 반응을 할 수 있다.
- **검증 범위:** 런타임은 Unity 6000.6에서 EditMode 5/5, PlayMode 46/46 통과, 경고 0(`-warnaserror+`)이다. 시뮬레이션 결과(경로 수, 도달 노드, 끝 노드)가 서버 `validation.simulate`와 같다는 것도 확인했다. **Unity 2022.3과 CI(T11)는 아직 검증하지 못했다.** 1단계 완료 기준의 "2022.3 LTS와 Unity 6 컴파일"은 아직 열려 있다.

### 1.4 C# 코드가 생기는 곳 (전부 결정적)

| 산출물 | 생성 주체 | 컴파일 검증 |
|---|---|---|
| `com.npcsim.runtime` 패키지 | 사람이 작성, 버전 관리 | Unity CI(버전 매트릭스)에서 컴파일과 PlayMode 테스트 |
| `NpcSimIds.g.cs` (상태, 변수, 노드 ID 상수, 선택 사항) | 서버의 **템플릿**(LLM 아님) | 템플릿 단위 테스트. 식별자 정규화(C# 키워드, 숫자 시작, 한글)를 테스트로 확인하고, 생성 결과 샘플을 Unity CI에서 컴파일 |
| 커스텀 액션 스텁 (`partial class` + `IActionHandler` 구현 뼈대) | 템플릿 | 위와 같음 |

LLM이 만든 C#은 v2에 존재하지 않는다. 그래서 self-healing 루프(코드 수리)는 없어지고, 데이터 검증 실패 시 **데이터 재생성**(design agent의 `previous_error` 재시도, 이미 v1에 있음)만 남는다.

**컴파일 검증 전략** `[R-3]`
- 런타임이 고정이므로, 컴파일 검증은 **런타임 패키지를 릴리스할 때 Unity CI에서 한 번** 하면 된다. 요청마다 하는 검증은 필요 없다.
- 템플릿 출력은 입력이 식별자 문자열뿐이다. 그래서 식별자 정규화 테스트와 대표 샘플 CI 컴파일로 충분하다고 본다.
- 서버에서 요청마다 하는 헤드리스 컴파일(dotnet SDK Docker 이미지 + 직접 만든 UnityEngine 스텁 어셈블리 + Roslyn)은 2차 리서치에서도 근거를 찾지 못했다(netstandard 참조 세트를 명시해야 할 가능성 있음). LLM이 만든 C#이 없어진 v2에서는 필요성도 낮다. **보류**로 두고 로드맵에서 뺀다. 사용자 C# 생성 기능을 다시 검토할 때만 재개한다.

### 1.5 인프라

- **저장소:** Cloud SQL(Postgres)이나 Firestore. 테이블은 `workspaces`, `api_keys`(해시로 저장), `projects`(World Spec), `npcs`, `npc_revisions`(전체 문서 스냅샷과 부모 리비전, 변경 사유), `jobs`.
- **작업 실행:** Cloud Tasks나 Pub/Sub로 job을 넣고 worker 엔드포인트가 처리한다. job 상태는 DB에 둔다. 인스턴스 수와 상관없이 조회되고, 서버가 재시작돼도 유지된다.
- **동시성 제한:** 현재 `MAX_ACTIVE_JOBS`(프로세스 메모리)를 워크스페이스 단위 쿼터(DB 카운터나 큐 동시성 설정)로 바꾼다.
- **인증:** 워크스페이스 API 키(`Authorization: Bearer nps_...`)를 쓰고, 대시보드는 같은 키로 로그인하거나 OAuth를 붙인다(2단계).
- **사용자 Gemini 키 (D3 확정):** v1 원칙(저장하지 않고 job 1회에만 사용)을 유지한다. 1~2단계에는 사용자 키 job을 요청을 받은 인스턴스 안에서 실행한다(현재 방식). 3단계에서 큐를 도입할 때 **KMS 봉투 암호화 + TTL 15분 이하**로 job payload에 넣고, 처리 직후 폐기한다.

**기준 코드(`5b5b4fe`)에 이미 있는 것 → 1단계는 이 위에 짓는다**
- 서명 세션 쿠키(`api_security.SessionCookieMiddleware`, `SESSION_SECRET`)와 `owner_id`별 job·결과 격리
- 요청 본문 한도 413(`RequestBodyLimitMiddleware`, 기본 64KB)
- 세션당 시간당 생성 한도(`MAX_GENERATIONS_PER_HOUR`, 기본 10)와 `MAX_ACTIVE_JOBS`
- 파일 기반 job 상태 영속화(인스턴스 1개 전제). Cloud Run에서는 `PERSIST_GENERATIONS` 기본값이 꺼짐
- 엄격한 blueprint 의미 검증(base_states 중복, 도달성, **순환 금지**, `max_dialogue_depth`)

따라서 1단계의 "소유자" 개념은 **세션 `owner_id`**로 한다. 3단계에서 워크스페이스 키 인증을 붙이면 `owner_id`를 워크스페이스 ID로 바꾸고, 세션 쿠키 방식은 익명 체험 모드로 남긴다.

---

## 2. 반복 편집 흐름

### 2.1 사용자 시나리오

1. 프로젝트를 만들고 World Spec을 설정한다(템플릿에서 시작하거나 LLM 초안을 받아 편집).
2. 컨셉을 입력해 NPC를 생성한다. 리비전 r1이 생기고 검증 리포트가 붙는다.
3. 대시보드 그래프 편집기에서 노드 텍스트를 직접 고친다. **LLM 호출 없이** r2가 생기고 즉시 재검증된다.
4. "이 노드 아래 분기 2개 추가", "이 NPC를 더 적대적으로" 같은 지시로 **범위를 정해 재생성**한다. r3가 diff 미리보기와 함께 생긴다.
5. 사용자가 diff를 승인하거나 되돌린다.
6. export로 zip을 받아 Unity에 넣는다. 다시 export하면 같은 ID라 에셋이 덮어써진다(씬 참조 유지).

### 2.2 편집 연산 (서버가 결정적으로 적용)

모든 편집은 **연산 목록**으로 표현한다. JSON Patch보다 도메인에 맞고 검증하기 쉽다.

| op | 인자 | 비고 |
|---|---|---|
| `update_node` | `node_id`, `fields{text, speaker, state_context}` | |
| `add_node` / `remove_node` | `node`, `node_id` | 삭제하면 그 노드를 가리키는 옵션은 검증 오류로 표시 |
| `add_option` / `update_option` / `remove_option` | `node_id`, `option_id`, ... | 옵션에도 안정 ID(`opt_...`) 부여 |
| `rename_state` | `from`, `to` | World Spec에서 하면 프로젝트의 모든 NPC에 전파 |
| `update_profile` | `fields` | |

### 2.3 부분 재생성 범위

| scope | LLM 입력 | LLM이 바꿀 수 있는 것 |
|---|---|---|
| `node_text` | 노드와 주변 문맥(부모, 자식 노드) | 해당 노드의 텍스트만 |
| `subtree` | 대상 노드와 지시문 | 대상 아래의 노드와 옵션 추가·수정(바깥은 잠금) |
| `tone` | 전체 문서와 지시문 | 텍스트만(구조와 ID 고정) |
| `ambient_lines` | 프로필 | 보너스 대사(v1 bulk_generator를 대체) |
| `full` | 컨셉 | 전체(새 리비전, ID 새로 부여) |

원칙: **LLM 출력은 연산 목록이나 잠긴 영역 밖만 채운 부분 문서로 받는다.** 서버가 적용한 다음 검증한다. 잠긴 ID를 건드리거나 범위를 벗어나면 그 출력은 거부하고 재시도한다. 각 scope마다 전용 `response_schema`를 둔다(배열 형식이라 가능, 1.3의 5-1).

**모델과 비용** `[R-4]` (2026-12-01 갱신)
- **기본 모델: `gemini-3.5-flash-lite`** (사용자 승인, 코드 반영 `claude/v2-phase1` `80a79b1`).
  - 공식 지원 중단 페이지(ai.google.dev/gemini-api/docs/deprecations)에 따르면 `gemini-2.5-flash`는 2026-12-01부터 `gemini-3.5-flash-lite`로 라우팅된다.
  - 요금은 1M 토큰당 입력 $0.30 / 출력 $2.50이다. **출력 요금에 thinking 토큰이 포함된다.**
- **temperature를 넣지 않는다**(사용자 승인). 문서상 이 모델은 `temperature`, `top_p`, `top_k`를 무시한다(실제 호출로는 미검증). 출력의 일관성은 샘플링 파라미터가 아니라 `response_schema` + 서버 검증 + 결정적 정규화(1.3.2)로 확보한다.
- **비용 측정:** T0과 T13은 응답 사용량 메타데이터에서 입력, 출력, thinking 토큰을 **따로** 기록한다. D4(요금제) 판단에 쓰는 생성 1회 비용은 thinking을 포함한 값으로 계산한다.
- **scope별 모델 배정(T0·T13 실측 반영, 2026-12-03):**
  - 이전 초안은 `full`/`subtree`에 상위 모델, 나머지에 Lite 모델을 배정했다. 이 배정은 기본 모델 변경으로 의미가 달라져서 **보류**했다.
  - **제안:** 1단계 v2 생성과 2단계 경량 편집(`node_text`, `ambient_lines`, `tone`)은 `gemini-3.5-flash-lite` 하나를 유지한다(T0 기본 24/24 `READY`, 지연 중앙값 2.0초, 호출당 약 $0.0018).
  - `subtree` 재생성과 복잡한 조건 분기에 상위 모델을 쓸지는 T13 실측(`docs/poc/bench-v1-v2.md`, 1단계 생성 20/20 `READY`, 평균 1.0회)으로 정하지 않고 2단계 `/regenerations` 실측에서 품질·비용을 본 뒤 정한다.
  - 모델 이름은 설정값으로 두고, scope별로 바꿀 수 있는 구조는 유지한다.
- **알려진 제약:**
  - 2.5 계열은 사용 이력이 없는 계정에서 접근이 제한될 수 있다(2026-12-02 부분 실측에서 이 키로 `gemini-2.5-flash-lite`는 404였다).
  - 3.5 계열에서 `generateContent` + `response_schema` 조합은 T0 38회 실측에서 38/38 HTTP 200으로 확인했다.
- 1단계에서 생성 1회의 평균 입력·출력 토큰을 기록해 실제 단가를 계산한다(완료 기준에 포함).

### 2.4 검증 (결정적, 매 리비전)

- **스키마:** Pydantic v2 모델로 검증한다(현재 `schemas.py`를 확장).
- **그래프:** root에서 모든 노드에 도달할 수 있는지, 끊긴 링크와 의도하지 않은 막다른 노드가 있는지(종료 노드는 `is_end`로 명시) 본다.
- **순환 정책:** 1단계는 기준 코드와 같이 **순환을 금지**한다(DAG). 깊이 계산과 v1 호환이 단순하다. 2단계에 "다른 질문 있어?"처럼 허브로 돌아가는 대화를 허용한다. 대신 그 노드에 `is_hub: true`를 명시해야 하고, 모든 순환에서 종료 노드로 빠져나갈 수 있어야 한다는 규칙을 둔다. 이때 깊이는 허브를 지나지 않는 경로 기준으로 잰다.
- **조건과 효과:** 변수가 선언돼 있는지, 타입에 맞는 비교인지, 어떤 조건으로도 열리지 않는 옵션이 있는지, 선언된 액션인지 본다.
- **시뮬레이션:** 변수 기본값과 사용자가 정한 시나리오(변수 프리셋)로 그래프를 BFS 탐색해 도달 경로 수, 최장 깊이, 상태 전이 표를 리포트한다. v1의 LLM 대화 로그를 대체한다.
- **콘텐츠 린트:** 빈 텍스트, 너무 긴 대사(설정 가능), 로컬라이즈 키 중복을 본다.
- 리포트 등급(`READY / NEEDS_REVIEW / FAILED`)은 v1 UI와 호환되게 유지한다.

### 2.5 API (v2)

모든 엔드포인트에 `Authorization: Bearer <workspace_key>`가 필요하다. 쓰기 요청은 `If-Match: <revision_id>`로 낙관적 동시성을 처리한다.

```text
# 프로젝트 / World Spec
POST   /api/v2/projects
GET    /api/v2/projects/{project_id}
DELETE /api/v2/projects/{project_id}                    (프로젝트와 NPC 전체 삭제, 되돌릴 수 없음)
PUT    /api/v2/projects/{project_id}/world-spec          (리비전 생성, 영향받는 NPC 재검증)

# NPC
POST   /api/v2/projects/{pid}/npcs                        {concept, npc_id?, max_dialogue_depth?, client_api_key?} → 202 + Location: /api/v2/jobs/{job_id}  (구현 PR #10)
GET    /api/v2/projects/{pid}/npcs
GET    /api/v2/projects/{pid}/npcs/{npc_id}               (최신 리비전 + 검증 리포트)
DELETE /api/v2/projects/{pid}/npcs/{npc_id}               (모든 리비전 삭제, 되돌릴 수 없음)
GET    /api/v2/projects/{pid}/npcs/{npc_id}/revisions
GET    /api/v2/projects/{pid}/npcs/{npc_id}/revisions/{rev_id}
GET    /api/v2/projects/{pid}/npcs/{npc_id}/diff?from=r1&to=r3

# 편집
POST   /api/v2/projects/{pid}/npcs/{npc_id}/edits         {base_revision, ops[]} → 200 {revision, validation}  (동기, LLM 없음)
POST   /api/v2/projects/{pid}/npcs/{npc_id}/regenerations {base_revision, scope, target, instruction} → 202 {job_id}
POST   /api/v2/projects/{pid}/npcs/{npc_id}/revisions/{rev_id}:revert

# 검증
POST   /api/v2/validate                                   {world_spec, npc_document} → 리포트 (저장 없이 검사. CI나 에디터 플러그인용)

# Export
GET    /api/v2/projects/{pid}/exports/unity.zip?include_runtime=&include_failed=   (동기, 1단계 구현 `650a414`)
# 2단계 이후(Yarn·CSV 형식 추가, 생성 시간이 동기 상한 240초에 가까워지면): POST /projects/{pid}/exports → 202 {job_id} + 다운로드 URL로 전환

# Job
GET    /api/v2/jobs/{job_id}                              {status, stage, result_ref, validation_summary, metrics, error, error_code}  (구현 PR #10)

# 가져오기
POST   /api/v2/projects/{pid}/imports                     (v1 full bundle JSON → v2 문서 변환, 또는 v2 프로젝트 번들 복원)
GET    /api/v2/projects/{pid}/bundle                      (v2 프로젝트 번들 다운로드: World Spec + NPC 최신 리비전들)
```

**프로젝트 생성 (`POST /api/v2/projects`, 확정 `18bdd59`)**
- `project_id`를 지정하면 그대로 쓴다. 생략하면 서버가 만든다.
- 다음 경우는 422로 거부한다: 형식 위반, 48자 초과, Windows 예약어, 앞뒤 공백이나 줄바꿈, 같은 owner 안에서 대소문자만 다른 기존 id
- 이미 있는 id면 409다.
- 생성 요청 본문은 기본 64KB 한도를 그대로 쓴다. 큰 World Spec은 프로젝트를 만든 뒤 `PUT world-spec`(2MB)으로 넣도록 API 오류 메시지와 대시보드에서 안내한다.

**NPC 목록 응답 (`GET /projects/{pid}/npcs`, 확정 `18bdd59`)**
- 항목마다 `npc_id`, `display_name`, `readiness`, `latest_revision_at`, `import_loss_count`를 준다.
- `readiness`는 **캐시에 있는 값만** 준다. 캐시가 없으면 `null`이고, 목록 조회에서는 검증을 계산하지 않는다(CPU 보호). 대시보드는 `null`을 "확인 전"으로 표시하고, 상세 화면을 열 때 계산된다.
- `latest_revision_at`은 이전의 `updated_at`을 대체한다(필드 이름 변경). 배포 전이므로 호환 필드는 두지 않는다.

**경로 결정(T8 전):** NPC는 항상 `/projects/{pid}/npcs/{npc_id}` 아래에 둔다. `npc_id`는 프로젝트 안에서만 유일하다.
- 이유 1: 저장소와 export가 프로젝트 단위다.
- 이유 2: `npc_id`는 `guard_kim`처럼 사람이 읽는 이름이고, `loc_key`, Yarn 제목, 파일 이름에 그대로 들어간다. 프로젝트마다 같은 이름을 쓸 수 있어야 한다.
- 이유 3: owner 전체에서 유일하게 만들면 프로젝트를 복사하거나 가져올 때 이름을 바꿔야 한다.

**T8 저장 정책 기본값** (환경 변수로 조정):

| 항목 | 영속 모드 (`PERSIST_GENERATIONS=true`, 로컬·자체 서버) | 메모리 모드 (`false`, Cloud Run 기본) |
|---|---|---|
| 저장 위치 | owner별 파일(T7) | 프로세스 메모리. 마지막 접근 후 24시간 TTL이 지나면 삭제 |
| owner당 프로젝트 | 20 | 5 |
| 프로젝트당 NPC | 100 | 20 |
| NPC당 리비전 | 50(넘으면 가장 오래된 것부터 삭제, 첫 리비전과 최신 리비전은 유지) | 10 |
| owner당 저장 총량 | 50MB | 10MB |
| 문서 1개(NPC) 크기 | 2MB | 2MB |

- 한도를 넘는 생성이나 저장은 409(개수)나 413(크기)로 막고, 무엇을 지우면 되는지 메시지에 담는다.
- 메모리 모드의 주 경로는 **프로젝트 번들 다운로드·업로드 복원**이다. v1의 "저장 꺼짐" UX를 그대로 이어받는다. 대시보드는 "이 서버는 작업을 보관하지 않습니다. 번들을 내려받으세요"라는 배너를 띄운다. health에 `v2_storage: "file" | "memory"`를 표시한다.
- **단일 프로세스 전제:** 1단계 배포는 Cloud Run `--max-instances=1`로 고정한다(파일 모드와 메모리 모드 모두). 인스턴스가 여러 개면 세션의 데이터가 다른 인스턴스에 있을 수 있다. 여러 인스턴스는 3단계(Postgres)에서 지원한다.

**요청 본문 한도:** 기준 코드의 기본 64KB를 유지하고, 라우트별로 올린다.
- `/edits`: 64KB(연산 목록만 받음)
- `/validate`, `PUT world-spec`: 2MB
- `/imports`: 해당 모드의 **owner 저장 총량과 같게** 둔다(파일 모드 50MB, 메모리 모드 10MB, `V2_MAX_OWNER_BYTES`를 따른다). 번들은 최신 리비전만 담으므로 저장 총량보다 클 수 없다. 그래서 같은 모드의 서버에서 받은 번들은 항상 복원할 수 있다. 파일 모드 서버에서 받은 큰 번들을 메모리 모드 서버에 올리면 413이 나며, 메시지에 "메모리 모드 한도 10MB"를 밝힌다. 압축(gzip) 업로드는 2단계 최적화로 미룬다(압축 해제 크기 상한을 함께 구현해야 함).
- **`/imports` 동시 업로드 제한(확정, `d22b694`):** 가져오기 본문은 owner 저장 총량만큼 클 수 있고, 요청이 끝날 때까지 메모리에 남는다. 그래서 동시 업로드 수를 제한한다.
  - 서버 전체 동시 4개, 세션당 1개(`V2_MAX_CONCURRENT_UPLOADS`, 기본 4)
  - 자리가 없으면 **본문을 받기 전에** 503 + `Retry-After: 2`
  - 본문 수신이 120초를 넘으면 408(`V2_UPLOAD_TIMEOUT_SECONDS`, 최소 10)
  - 본문은 CPU 슬롯을 잡기 전에 다 받는다. 느린 업로드가 CPU 슬롯을 붙잡지 않게 하기 위해서다.

**T8 구현 중 추가된 것 (사후 승인, `ab65240`)**
- **메모리 모드 서버 전체 총량 256MB:** 넘으면 503과 `Retry-After`를 낸다. 승인. 환경 변수로 조정할 수 있어야 하고(`V2_MEMORY_TOTAL_BYTES`), Cloud Run 메모리는 1GiB 이상으로 배포한다(README 배포 절에 명시).
- **`DELETE /projects/{pid}`, `DELETE /projects/{pid}/npcs/{npc_id}`:** 승인. 409 한도에서 빠져나오는 유일한 방법이다. 모든 리비전을 지우며 되돌릴 수 없다. 대시보드는 확인 대화상자를 띄우고 "먼저 번들을 내려받으세요"라고 안내한다(T12). 2.5 API 목록에 포함한다.
  - **응답은 204가 아니라 200**이다(`1eea0f1`). 본문은 `{"deleted": {"project_id", "npc_id"?, "revisions": n}, "irreversible": true, "message": "..."}`이고, 클라이언트가 무엇이 지워졌는지 표시할 수 있게 한다.
- **번들에 `import_losses` 포함:** 승인. 1.3.3의 손실 기록 유지와 같은 이유다(번들을 내려받았다가 복원해도 손실 기록이 남아야 함).

**번들 복원 정책 (확정)**
- 복원은 **새 프로젝트이거나 NPC가 없는 프로젝트에만** 한다. 전부 쓰거나 전부 쓰지 않는다(기존 구현 유지). 기존 NPC를 덮어쓰는 복원은 1단계에 없다.
- **중간에 끊긴 복원 정리(확정, `d22b694`, 파일 모드):** NPC가 없는 기존 프로젝트로 복원할 때는 먼저 표시 파일 `.restore-pending`을 쓴다. 이 파일에는 복원할 World Spec 리비전 번호와 NPC별 sha256이 들어간다. 그다음 문서들을 쓴다.
  - 복원이 끝나기 전에 프로세스가 죽으면 **서버가 시작할 때**(`cleanup_orphans`)나 **그 프로젝트에 다시 복원할 때**(`restore_project`) 정리한다. NPC 저장·삭제나 `PUT world-spec`은 정리를 일으키지 않는다.
  - **남은 차이:** 시작 시 정리가 실패한 상태에서 사용자가 `PUT world-spec`을 먼저 하면, 표시된 리비전보다 새 리비전이 생긴다. 그러면 다음 정리는 복원이 끝난 것으로 보고, 끊긴 복원이 남긴 NPC를 지우지 않는다. 이 NPC들은 사용자가 직접 삭제해야 한다. 데이터가 사라지는 쪽이 아니라 남는 쪽이라 1단계에서는 받아들인다.
  - 정리 대상은 **복원이 쓴 그대로인 NPC만**이다. 그 뒤에 만들거나 고친 것은 지우지 않는다.
  - 표시된 World Spec 리비전이나 그보다 새 리비전이 있으면 복원이 끝난 것으로 보고 모두 남긴다.
- 각 문서의 스키마 검증과 id 중복 검사는 그대로 하고, World Spec과의 **참조 오류는 막지 않고 받아들인다**. 번들의 최신 리비전이 마지막 World Spec 변경보다 오래되었을 수 있고, 복원 때문에 작업을 잃으면 안 되기 때문이다.
- 대신 복원 직후 모든 NPC를 다시 검증한다. 응답에 NPC별 readiness와 실패한 NPC 목록을 담고, 각 NPC의 최신 리비전 리포트에서도 확인할 수 있게 한다. 대시보드는 "복원됨, N개 NPC 확인 필요"를 표시한다.

**CPU를 쓰는 엔드포인트의 호출 한도 (세션 단위, 환경 변수로 조정)**

| 라우트 | 기본 한도 | 비고 |
|---|---|---|
| `POST /validate` | 분당 30회 | 2MB 문서는 약 0.4초 |
| `POST /imports` | 시간당 10회 | 변환·복원과 다른 NPC 재검증 포함 |
| `PUT world-spec` | 분당 10회 | 프로젝트의 모든 NPC를 다시 검증함 |
| `GET /exports/unity.zip` (T9) | 시간당 30회 | CPU 동시 실행 상한 적용(별도 타임아웃 없음: LLM 호출이 없고 실측 몇 초. job 방식으로 바꿀 때 타임아웃을 함께 넣는다) |
| `POST /edits` (2단계) | 분당 60회 | |
| GET 조회 (캐시 적중) | 한도 없음 | 검증 리포트를 캐시에서 읽기만 함 |
| GET NPC 조회 (리포트 계산 필요) | 분당 120회 (`V2_REPORT_COMPUTES_PER_MINUTE`) | 캐시가 없어 계산하는 읽기만 센다. 넘으면 429. CPU 상한도 적용. 120은 대시보드 export 미리 보기가 꽉 찬 프로젝트(NPC 100개)의 NPC를 차례로 여는 양에 맞춘 값 |

- 한도를 넘으면 429와 `Retry-After`를 낸다. 기존 `MAX_GENERATIONS_PER_HOUR`(생성 job)와 같은 세션 키로 센다. 인증은 1단계 전체와 같이 서명 세션 쿠키로 한다.
- **프로세스 전체 동시 실행 상한:** CPU를 쓰는 검증·변환·export 작업은 동시에 2개까지만 실행한다(`V2_MAX_CPU_TASKS`, Cloud Run 1 vCPU 기준). 넘으면 바로 503과 `Retry-After: 2`를 낸다. 세션 쿠키를 새로 받으면 세션 한도를 우회할 수 있으므로, 이 전역 상한이 실제 방어선이다.
  - **세션당 1슬롯(확정, `d22b694`):** CPU를 쓰는 모든 v2 라우트에서 한 세션은 슬롯을 하나만 가질 수 있다. 한 세션에서 병렬로 호출하는 API 클라이언트는 두 번째 요청부터 503 + `Retry-After: 2`를 받는다. 한 세션이 전역 슬롯 2개를 모두 차지하지 못하게 하기 위해서다.
- **남은 위험(1단계에서 받아들임):** 세션 쿠키를 여러 개 받으면 세션 단위 제한(호출 한도, 세션당 1슬롯, 세션당 1업로드)을 모두 우회할 수 있다. 그러면 전역 CPU 슬롯 2개와 업로드 자리 4개를 혼자 다 차지해, 다른 사용자가 503을 받게 할 수 있다.
  - 데이터 유출이나 비용 증가는 없다(LLM 호출 없음, owner 격리 유지). 영향은 가용성 저하에 그친다.
  - 대응은 3단계에서 한다: 워크스페이스 키 인증, IP 단위 한도, Cloud Armor 같은 앞단 rate limit.

**검증 리포트 캐시 (확정, T9 다음 작업)**
- 리비전은 바뀌지 않으므로 검증 리포트도 캐시할 수 있다. 캐시 키는 `(npc 리비전 ID, World Spec 리비전 ID, VALIDATOR_VERSION)`이다.
  - `VALIDATOR_VERSION`은 검증 규칙이 바뀔 때 올리는 코드 상수다. 배포 후 규칙이 바뀌면 캐시가 자동으로 무효가 된다.
  - World Spec이 새 리비전으로 바뀌면 키가 달라지므로 다시 계산한다.
- **계산 시점:** 리비전을 쓸 때(생성, 가져오기, 복원, 2단계 편집) 계산해 리비전과 함께 저장한다. World Spec 변경 뒤 처음 GET하거나 `VALIDATOR_VERSION`이 올라간 뒤처럼 캐시가 없으면 GET에서 계산해 저장한다. 이때만 CPU 동시 실행 상한(`V2_MAX_CPU_TASKS`)을 거치고, 상한에 걸리면 503 + `Retry-After`를 낸다.
- **보관 위치:** 리비전과 같은 저장소(파일 모드는 리비전 옆 파일, 메모리 모드는 메모리)에 둔다. 리포트는 문서보다 훨씬 작지만, owner 저장 총량에 포함해 센다.
- **캐시는 언제든 버릴 수 있다(확정, `540894e`):** 문서를 저장할 자리가 모자라면 캐시부터 지운다. 캐시 때문에 저장이나 번들 복원이 413이 나면 안 되기 때문이다. 지운 캐시는 다음 GET에서 다시 계산된다(CPU 상한 경로).
  - 계산은 쓰기 잠금 밖에서 한다.
  - `PUT world-spec`이 하는 다른 NPC 재검증은 빠른 상한(시뮬레이션 1,000)을 쓰므로 그 결과는 캐시하지 않는다. 전체 리포트는 각 NPC의 첫 GET에서 계산해 캐시한다.
- `import_losses`는 캐시된 리포트에 합치지 않는다. 응답을 조립할 때 리비전 메타데이터에서 붙인다(1.3.3). 손실이 해소되어도 캐시를 무효로 만들 필요가 없다.
- 효과: 보통은 GET이 디스크나 메모리에서 읽기만 하므로, GET을 반복해도 CPU를 계속 쓰지 않는다.
  - **예외(확정, `d22b694`):** owner 저장 총량 근처에서는 캐시를 쓰지 않는다(캐시가 작업 공간을 차지하지 않게). 이때는 GET마다 다시 검증한다.
  - 이 경우 CPU 사용은 **없어지지 않고** 분당 120회 계산 한도와 CPU 상한으로 묶일 뿐이다. 저장 총량을 줄이면(NPC나 프로젝트 삭제. 리비전 하나만 지우는 API는 없다) 캐시가 다시 쓰인다.

v1 엔드포인트(`/api/v1/*`)는 1단계 동안 유지하고 이후 deprecated로 표시한다.

---

## 3. Export 형식

### 3.1 Unity zip (기본)

**T9 확정 구성** (런타임 `com.npcsim.runtime` 0.1.0, `claude/unity-runtime-5b0d17` `5de51df`의 임포터 동작 기준)

```text
npcsim-{project_id}-{yyyyMMdd-HHmmss}.zip          ← Unity 프로젝트 루트에 그대로 풀면 된다
├─ Assets/NpcSim/{project_id}/
│  ├─ README.md                       설치·연결 안내(TextAsset으로 보임, 무해)
│  ├─ npcsim-manifest.json            export 메타데이터(아래). 임포터 대상이 아님(TextAsset)
│  ├─ WorldSpec.npcworld.json         → WorldSpecAsset
│  ├─ Npcs/
│  │  ├─ {npc_id}.npc.json            → NpcDefinition (WorldSpec은 상위 폴더에서 자동으로 찾음)
│  │  └─ ...
│  ├─ Localization/
│  │  └─ strings.ko.csv               loc_key,ko (1단계는 한국어 1열)
│  └─ Reports/
│     └─ validation-report.json       export 시점 NPC별 검증 리포트
└─ Packages/                           (선택: include_runtime=true일 때만)
   └─ com.npcsim.runtime-{ver}.tgz    오프라인·비공개 설치용
```

**파일 이름과 경로 규칙**
- **zip 루트에는 파일을 두지 않는다.** `Assets/NpcSim/{project_id}/`와 (선택) `Packages/*.tgz` 아래에만 둔다. 사용자가 프로젝트 루트에 풀어도 기존 파일(`README.md`, `Packages/manifest.json` 등)을 덮어쓰지 않는다. 이전 초안의 루트 `README.md`, `manifest.json`은 이 이유로 옮겼다.
- 폴더 이름에는 표시 이름 대신 **`project_id`**(ASCII)를 쓴다. NPC 파일은 **`{npc_id}.npc.json`**이다. id는 바뀌지 않으므로 다시 export해도 경로가 같다. Unity는 같은 경로에 덮어쓴 파일의 GUID를 유지하고, 임포터의 메인 오브젝트 식별자도 고정(`"main"`)이므로 씬과 프리팹 참조가 유지된다. 이는 T10 테스트로 확인했다.
- **파일 이름으로 쓰는 id는 저장할 때 미리 막는다(확정):** `project_id`와 `npc_id`가 대상이다. 생성, 가져오기, 복원, 프로젝트 생성 때 다음 경우를 **422**로 거부한다. export 단계의 409 검사는 이미 저장된 데이터를 위한 마지막 방어선으로 남긴다.
  - 같은 프로젝트 안에서 대소문자만 다른 `npc_id`(`Guard`와 `guard`). Windows와 macOS 기본 파일 시스템에서는 같은 파일이 된다.
  - 같은 owner 안에서 대소문자만 다른 `project_id`(확정, `18bdd59`). 생성과 복원에서는 422, export에서는 409(마지막 방어선)다.
    - 이유 1: 한 사용자가 두 프로젝트를 같은 Unity 프로젝트에 풀면 `Assets/NpcSim/{project_id}/` 폴더가 합쳐진다. 그러면 WorldSpec이 두 개가 되어 임포터가 엉뚱한 것을 쓴다.
    - 이유 2: 파일 모드 서버가 대소문자를 구분하지 않는 파일 시스템(Windows, macOS)에서 돌면 owner 저장 폴더도 겹친다.
    - 다른 owner끼리는 저장 공간이 분리되어 있으므로 허용한다.
  - Windows 예약어: `con`, `prn`, `aux`, `nul`, `com1`~`com9`, `lpt1`~`lpt9`(대소문자 무관). 확장자가 붙어도 예약어로 취급된다.
  - v1 변환(T5)에서 이 규칙에 걸리는 이름이 생기면 `_npc` 접미사를 붙이고 경고한다.
- **id 길이 상한(확정):** `project_id` 48자, `npc_id` 64자. 노드, 옵션, 앰비언트 id는 파일 이름에 쓰지 않으므로 128자를 유지한다.
  - zip 안 상대 경로의 최대 길이는 `Assets/NpcSim/` 14 + 48 + `/Npcs/` 6 + 64 + `.npc.json` 9 = **141자**이고, Unity가 붙이는 `.meta`를 더하면 146자다. 프로젝트 경로가 약 110자 이하이면 Windows 260자 제한 안에 든다.
  - README에 "Unity 프로젝트 경로는 짧게(100자 이하 권장)"를 적는다.
  - export는 상대 경로가 160자를 넘는 파일이 있으면 409로 거부한다(상한 변경에 대비한 방어선).
  - v1 변환과 복원에서 길이를 넘는 id는 앞부분 + `_` + sha256 앞 8자리로 줄이고 경고한다.
  - **확정(`540894e`):** 자동으로 고쳐 쓰는 것은 **v1 변환과 복원에서 길이가 넘을 때뿐**이다.
    - 요청에서 직접 지정한 id(`?npc_id=`, 프로젝트 생성 본문)는 고쳐 쓰지 않고 422를 낸다. 사용자가 고른 이름을 서버가 바꾸면 안 되기 때문이다.
    - 복원에서도 예약어나 대소문자 충돌은 422다. v2 번들은 이미 이 규칙 아래에서 만들어졌으므로, 걸린다면 비정상 데이터로 본다.
    - v1 변환에서만 예약어에 `_npc` 접미사를 붙인다. v1 이름은 사용자가 고칠 기회가 없었기 때문이다.
  - **배포 전 데이터 비호환:** 상한을 줄이기 전(`540894e` 이전)에 이 브랜치로 저장한 48자/64자 초과 데이터는 읽을 수 없다. 아직 배포 전이므로 마이그레이션은 하지 않는다. 로컬 `outputs/` 데이터는 지우고 다시 만든다.
- **에셋 이름:** Unity는 임포트한 메인 에셋 이름을 파일 이름(`guard_kim.npc`)으로 덮어쓴다. 게임 코드와 README 예제는 에셋 이름 대신 `NpcDefinition`의 `npc_id` 필드를 쓰도록 안내한다.
- **WorldSpec 찾기:** 임포터는 NPC 파일이 있는 폴더부터 위로 올라가며 처음 찾은 `*.npcworld.json`(같은 폴더에 여럿이면 이름순 첫 번째)을 쓴다. 그래서 프로젝트 폴더마다 정확히 하나의 `WorldSpec.npcworld.json`을 두고, `Assets/NpcSim/` 바로 아래에는 두지 않는다. 이 규칙도 README에 적는다. 이 레이아웃이면 여러 프로젝트를 한 Unity 프로젝트에 함께 넣어도 섞이지 않는다.
- **씬 파일은 넣지 않는다.** 직렬화 형식이 Unity 버전마다 다르다. 샘플 UI도 런타임 패키지 샘플처럼 코드로 만든다.
- **`Generated/`(`NpcSimIds.g.cs`, 액션 스텁)는 1단계 zip에 넣지 않는다**(2단계). `.meta`도 넣지 않는다.
- **결정성:** zip 항목은 경로순으로 정렬하고, 항목 수정 시각은 고정값(1980-01-01 00:00)으로 둔다. 같은 입력이면 `npcsim-manifest.json`의 `generated_at` 외에는 바이트가 같다. zip 파일 이름의 시각은 내려받기용 표시일 뿐이다.

**어떤 NPC를 넣는가**
- `READY`와 `NEEDS_REVIEW`인 NPC는 넣는다.
- `FAILED`인 NPC(끊긴 링크, 순환 등)는 기본으로 **빼고** manifest의 `skipped`에 사유와 함께 적는다. `include_failed=true`로 강제로 넣을 수 있다. 빼는 이유는 런타임 임포트 경고나 진행 불가 대화가 게임에 들어가는 것을 막기 위해서다.
- 다시 export해도 예전에 넣었다가 지금은 빠지거나 삭제된 NPC 파일은 사용자 프로젝트에서 지워지지 않는다. manifest의 `npcs[]` 목록과 비교하라고 README에 안내한다. 자동 삭제는 하지 않는다.

**`npcsim-manifest.json`**
```json
{
  "export_type": "npcsim.unity-export",
  "export_format_version": 1,
  "schema_version": "2.0",
  "generated_at": "2026-11-29T12:00:00Z",
  "project": {"project_id": "...", "name": "...", "world_spec_revision": "..."},
  "runtime": {
    "package": "com.npcsim.runtime",
    "min_version": "0.1.0",
    "git_url": "https://github.com/esin3329/NPC-Simulator.git?path=/unity/com.npcsim.runtime#runtime-v0.1.0",
    "bundled_tgz": null
  },
  "npcs": [{"npc_id": "guard_kim", "revision_id": "...", "readiness": "READY", "file": "Npcs/guard_kim.npc.json", "import_losses": 0}],
  "skipped": [{"npc_id": "...", "readiness": "FAILED", "reason": "broken_link"}],
  "files": [{"path": "WorldSpec.npcworld.json", "sha256": "..."}]
}
```
`files[].path`는 `Assets/NpcSim/{project_id}/` 기준 상대 경로다. manifest 자신은 `files`에 넣지 않는다.

**README.md (zip 안) 필수 항목**
1. **런타임 설치(택 1):**
   - 기본: Package Manager → Add package from git URL → `…NPC-Simulator.git?path=/unity/com.npcsim.runtime#runtime-v{ver}`. 저장소 공개(D1)와 `runtime-v0.1.0` 태그가 있어야 한다. 태그는 T11/T14에서 만든다.
   - 오프라인: zip의 `Packages/com.npcsim.runtime-{ver}.tgz`를 쓴다. `Packages/manifest.json`의 dependencies에 `"com.npcsim.runtime": "file:com.npcsim.runtime-{ver}.tgz"`를 추가한다.
   - 요구 Unity: 2022.3 이상
2. **데이터 넣기:** zip을 프로젝트 루트에 푼다(덮어쓰는 기존 파일 없음).
3. **연결 3단계:** GameObject에 `NpcController` 추가 → `definition`에 `{npc_id}.npc` 에셋 지정 → `NodeEntered`, `DialogueEnded` 이벤트를 UI에 연결한다. 패키지 샘플 "Basic Dialogue (uGUI)"를 가리킨다.
4. **런타임 동작 메모:** 1.3.4의 시작 불가·진행 불가 정책과 `CanStartDialogue`
5. 프로젝트 고유 액션은 `IActionHandler`로 등록한다. 등록하지 않은 액션이 실행되면 경고가 난다.
6. 다시 export하면 덮어쓰고, 지운 NPC는 직접 삭제한다.
7. `validation-report.json`에서 `NEEDS_REVIEW` NPC와 `import_losses`를 확인한다.

**`.json`과 ScriptedImporter를 쓰는 이유(유지):** 서버에서 `.asset`(YAML)을 만들면 GUID를 관리해야 하고 Unity 버전마다 직렬화 형식도 다르다. 그래서 피한다.

### 3.2 어댑터

| 우선순위 | 포맷 | 대상 | 변환 방식과 손실 |
|---|---|---|---|
| 1 | `yarn` (.yarn + Yarn Project) | Yarn Spinner 사용 팀 (무료·오픈소스, 3.x는 Unity 2022.3 이상) | 노드는 Yarn 노드(`title: npc_{npc_id}_{node_id}`, 1.3.2), 옵션은 `->`, 조건은 `<<if>>`나 옵션 뒤 조건, 효과는 `<<set>>`과 커스텀 커맨드. 상태 FSM은 변수 `$npc_{name}_state`로 표현. 프로필과 수치는 같은 zip의 JSON으로 제공. Yarn 현지화 기능(스프레드시트)과 `loc_key`를 연결 |
| 2 | `json` (원본) | 자체 엔진, Godot 등 | 없음 |
| 3 | `csv` | 번역과 기획 검토 | 텍스트만 |
| 미정 | `ink`, articy, Pixel Crushers Dialogue System | 해당 도구 사용 팀 | 포맷 세부를 확인하지 못했다. 수요가 확인되면 조사부터 한다 |

Yarn export zip 구성:

```text
Assets/NpcSim/{ProjectName}/Yarn/
├─ {ProjectName}.yarnproject
├─ guard_kim.yarn
└─ ...
Assets/NpcSim/{ProjectName}/Data/   (WorldSpec, NPC 프로필 JSON: 위 3.1과 동일)
```

**대상 버전:** Yarn Spinner Core **v3.3.x**, Unity 패키지 **v3.2.x** 기준(2차 리서치 시점). export `manifest.json`에 `yarn_target_version`을 기록한다.

**문법 대응 (확인됨):**
- 옵션 조건: `-> 텍스트 <<if $var >= 10>>`. 여러 조건은 `and`로 묶는다.
- 한 번만 나오는 대사나 옵션: `<<once>>`. v2 스키마에 `once: bool`을 둘지는 2단계에 정한다.

**`#line` 태그 결정:** 리서치는 "생성 단계에서 넣지 말고 컴파일러에 맡기라"고 권했다. 하지만 **우리는 `loc_key`에서 결정적으로 만든 `#line:` 태그를 직접 넣는다.**
- 이유: 컴파일러나 에디터가 자동으로 붙인 태그는 우리가 파일을 다시 export하면 사라지거나 바뀐다. 그러면 기존 번역 연결이 깨진다. 우리 문서에서 만든 `loc_key`는 노드 ID 기반이라 export를 반복해도 같고 고유하다.
- 조건: 태그 문자 규칙과 고유성은 서버에서 검증하고, ysc 샘플 컴파일(6절 2단계 작업)로 확인한다. 직접 넣은 태그가 거부되면 리서치 권고대로 바꾼다.

**미확인:**
- 커스텀 커맨드 선언 방식(Unity 문서 "Creating Commands and Functions")
- ysc CLI의 최신 버전 동작, 라이선스, 이미지 크기. ysc가 `.yarnc`와 Lines/Metadata CSV를 만든다는 것은 공식 README로 확인했다.

2단계 착수 전에 확인한다.

검증: 공식 컴파일러(ysc)로 export 결과를 CI에서 컴파일한다. 서버 안에서 export 직전에 컴파일할지는 ysc 라이선스와 이미지 크기를 확인한 다음 정한다.

### 3.3 런타임 패키지 공개 API (초안)

```csharp
namespace NpcSim {
  public class NpcController : MonoBehaviour {
    public NpcDefinition definition;
    public string CurrentState { get; }
    public DialogueView CurrentNode { get; }               // 텍스트, speaker, 사용 가능한 옵션
    public event Action<DialogueView> NodeEntered;
    public event Action<string, string> StateChanged;      // from, to
    public event Action DialogueEnded;
    public void StartDialogue();
    public void ChooseOption(int index);                    // v1 API 이름 유지
    public void SetState(string state);
  }
  public interface IConditionEvaluator { bool Evaluate(Condition c, INpcVariables vars); }
  public interface IActionHandler { string ActionId { get; } void Execute(ActionCall call, NpcController npc); }
  public interface INpcVariables { object Get(string key); void Set(string key, object value); }
}
```

UI는 패키지에 넣지 않는다(이벤트만 제공). 샘플 씬에 uGUI 예제 대화창을 넣는다.

---

## 4. 단계별 로드맵

### 1단계: MVP "Unity에 바로 들어가는 NPC" (약 3~4주)

범위:
- v2 데이터 스키마(World Spec, 타입 있는 조건과 효과, 안정 ID, `schema_version`)와 Pydantic 모델
- design agent를 v2 스키마로 전환하고 developer agent, self-healing, LLM sandbox를 제거
- 결정적 검증기(스키마, 그래프, 조건, 시뮬레이션)
- `com.npcsim.runtime` 0.1: `NpcController`, `NpcDefinition`, JSON 임포터, 변수 저장소, 기본 조건·액션, 샘플 씬
- Unity zip export(3.1. 선택 항목 제외)
- v1 번들 → v2 변환기
- 인증과 영속화는 기준 코드를 그대로 쓴다: 서명 세션 쿠키 `owner_id`, 파일 기반 job 상태, 413 한도, 시간당 한도. v2 문서(프로젝트, NPC 리비전)도 같은 방식으로 owner 단위 파일에 저장한다(인스턴스 1개 전제)
- 런타임 패키지 공개(D1): 이 저장소의 `unity/com.npcsim.runtime/`에 두고 git URL UPM(`...git?path=/unity/com.npcsim.runtime#runtime-v0.1.0`)으로 배포한다. zip export에 `.tgz` 동봉 옵션을 둔다

완료 기준:
- [ ] Unity 2022.3 LTS와 Unity 6에서 런타임 패키지가 경고 없이 컴파일되고 PlayMode 테스트가 CI에서 통과한다
- [ ] `nodes` 배열 형식 + `response_schema`로 생성할 때 JSON 파싱과 형태 오류로 재시도하는 비율을 v1 대비 수치로 기록한다
- [x] 샘플 컨셉 20개로 생성한 NPC 20개가 모두 서버 검증 `READY`이거나 사람이 읽을 수 있는 오류를 낸다(이상 종료 0건) (아래 판정 3번, T13 20/20 `READY`)
- [ ] 같은 컨셉 20개를 v1(LLM C#)으로 생성해 Unity에서 바로 컴파일된 비율을 측정하고, v2의 성공률과 함께 기록한다(직접 비교 근거 확보)
- [ ] 새 Unity 프로젝트에서 zip을 풀고, 패키지를 추가하고, NPC를 씬에 배치해 대화를 끝까지 진행하기까지 README만 보고 **10분 안에** 할 수 있다(사내 테스터 3명)
- [ ] 같은 NPC를 다시 export해서 덮어써도 씬에 있는 `NpcController.definition` 참조가 유지된다
- [x] 생성 1회의 LLM 호출이 평균 2회 이하다(v1 대비 비용 감소를 수치로 기록) (아래 판정 7번, T13 평균 1.0회)
- [x] v1 회귀 테스트 중 남는 범위(키 처리, 비용 방어)가 통과한다 (아래 판정 8번)

#### 1단계 완료 기준 판정 (T14)

2026-12-03, `main` `70bc0a4` 기준으로 `claude/v2-docs` 브랜치에서 점검했고, 같은 날 `main` `7f9fafc`(PR #6·#9·#10), `c7b643e`(PR #11·#12), `0a52b93`(P2 PR #13~#16 머지)을 거쳐 **`main` `d892b5c`(PR #17·#18 병합 완료) + T13 20컨셉 라이브 실측(`docs/poc/bench-v1-v2.md`)**에서 갱신했다. 같은 날 T0 38회 라이브 실측(`scripts/poc_gemini_schema.py --live`, `docs/poc/gemini-schema.md`)에 이어 **T13 `scripts/bench_v1_v2.py --live --mode both --limit 20`(40/40 실행, `stopped: "completed"`, 총 추정 비용 $0.263606)을 완료**해 3번과 7번이 "통과"가 되었고 2번과 4번은 근거가 늘었다. 8번의 테스트 수는 **564건**으로 갱신했다. 8개 중 **통과 3개(3·7·8번), 일부 확인 3개(2·4·6번), 미확인 2개(1·5번)**이다. 3번과 7번의 통과는 **서버 측 생성 파이프라인**(스크립트가 `run_generate_npc_pipeline`을 직접 호출하고 Unity zip을 export)의 결과이며, v1 C#의 Unity 컴파일 성공률과 v2 zip의 Unity 임포트는 **미실측**이다(Unity Editor/T11 필요). "미확인"은 실제로 해 보지 못했다는 뜻이며, 통과로 세지 않는다.

| # | 기준 | 판정 | 근거 |
|---|---|---|---|
| 1 | Unity 2022.3, Unity 6 컴파일과 PlayMode 테스트(CI) | **미확인** | `unity-runtime` 워크플로가 `main` `70bc0a4`에서 두 Unity 버전 모두 "Check the Unity license secrets" 단계에서 실패했다(run 46817830218). `UNITY_LICENSE`, `UNITY_EMAIL`, `UNITY_PASSWORD`가 등록되지 않아 컴파일과 테스트가 실행되지 않았다. 사용자 조치가 필요하다(5.2) |
| 2 | JSON 파싱·형태 오류 재시도 비율을 v1 대비 수치로 기록 | **일부 확인** | **v2 쪽은 T0 38회 실측과 T13 20컨셉 실측으로 기록했다**(2026-12-03). T0(`docs/poc/gemini-schema.md`): 기본 스키마 24/24와 최대 World Spec(enum 452) 6/6에서 HTTP 400 0건, JSON 파싱·형태 오류 0건, 검증 `READY` 24/24와 5/6(나머지 1건은 `depth_exceeded`로 실제 파이프라인에서는 `previous_error` 재시도 대상). 파싱 실패는 `max_output_tokens=512` 설정에서 `MAX_TOKENS`로 잘린 1건뿐이다. **T13(`docs/poc/bench-v1-v2.md`) 추가:** v2 재시도 **0/20(0%)**(20건 모두 호출 1회), v1 self-healing **14/20(70%)**(총 15회 루프, 평균 호출 3.85회, 3~5회). 다만 **v1 내부의 JSON 파싱·형태 오류 재시도만 따로 분리해 집계하지는 않았다**(self-healing 전체와 호출 수만 기록). 그래서 "파싱·형태 오류 재시도 비율"의 v1 단독 수치는 없고 "일부 확인"을 유지한다 |
| 3 | 컨셉 20개 → 20개 모두 `READY`이거나 읽을 수 있는 오류 | **통과** | **T13 20컨셉 라이브 실행(2026-12-03, `main` `d892b5c`, `scripts/bench_v1_v2.py --live --mode both --limit 20`, `docs/poc/bench-v1-v2.md`)에서 v2가 20/20 `READY`(100%)**였다: `issue_count = 0` 20/20, `budget_overrun = 0` 20/20, 이상 종료 0건(`failed_or_error_count = 0`), Unity zip export 20/20, 재시도 0건, 모델 `gemini-3.5-flash-lite`. 이전에는 T1b·T2(PR #6), T6(PR #10, `pipeline_v2.py`), `POST /api/v2/projects/{pid}/npcs`·`GET /api/v2/jobs/{job_id}`(`api_v2.py`)가 Gemini mock 테스트만 통과했고, T0 24/24 `READY`는 재시도 없는 스키마 수용 PoC였다. **한계:** 스크립트가 서버 함수를 직접 호출한 결과라 대시보드 브라우저 생성(T12b)은 실제 키로 확인하지 않았고, Unity 임포트는 하지 않았다. 표본은 컨셉 20개 × 1회다 |
| 4 | v1(LLM C#) 컴파일 성공률과 v2 성공률 비교 | **일부 확인** | T13 20컨셉에서 **v2 20/20 `READY`와 Unity zip export 20/20**, **v1 20/20 C# 생성**(`v1_cs/<slug>.cs` 20건 저장, 정적 QA 최고 등급 `NEEDS_UNITY_COMPILE` 20/20)까지 측정했다(`docs/poc/bench-v1-v2.md`). 비교의 핵심인 **v1 C#의 실제 Unity 컴파일 성공률과 v2 zip의 Unity 임포트 성공률은 `미실측`**이다. Unity Editor/T11(라이선스 secret 필요)에서 일괄 컴파일·임포트를 실행해야 채워진다. v1의 `NEEDS_UNITY_COMPILE`과 v2의 `READY`는 같은 보증이 아니므로 서버 측 수치만으로 "컴파일 성공률 비교"를 완료로 세지 않는다 |
| 5 | README만 보고 10분 안에 Unity에서 대화 끝까지(테스터 3명) | **미확인** | 서버 쪽 순서(프로젝트 만들기 → v1 샘플 가져오기 `READY` → export zip)는 실제 서버와 `tests/test_docs.py`로 확인했다. `include_runtime=true`는 임시 점검에서 200이었다(자동 테스트 없음). Unity 쪽 단계는 Unity가 없어 실행하지 못했고 테스터도 0명이다 |
| 6 | 다시 export해도 `NpcController.definition` 참조 유지 | **일부 확인** | 서버 쪽만 확인: 같은 입력이면 zip의 바이트가 같고 경로가 같다(`tests/test_v2_export.py` `test_same_input_and_time_give_identical_bytes` 등). Unity 쪽 GUID 유지 테스트(`NpcJsonImporterTests`)는 작성되어 있지만 실행 결과가 없다(1번과 같은 이유) |
| 7 | 생성 1회의 LLM 호출 평균 2회 이하 | **통과** | **T13 20컨셉 라이브(`docs/poc/bench-v1-v2.md`):** v2 평균 LLM 호출 **1.0회**(20건 모두 1회, 기준 ≤ 2회 충족) vs v1 **3.85회**(3~5회), **-74.0%**. NPC당 평균 추정 비용 v2 **$0.001735** vs v1 **$0.011445**(**-84.8%**, 약 6.6배 절감), 평균 입력 토큰 348.8 vs 4,701.4(-92.6%), 평균 출력 토큰 652.1 vs 4,013.9(-83.8%), 중앙 지연 2.38초 vs 11.38초(-79.1%). 단가는 입력 $0.30 / 출력(thinking 포함) $2.50 per 1M 토큰이며 응답에 thinking 토큰은 기록되지 않았다(0). 이전에는 mock 테스트(`tests/test_v2_pipeline.py`의 `test_a_critical_problem_is_retried_and_the_average_stays_within_two_calls`)와 T0의 호출 1회 비용(약 $0.0018)만 있었다 |
| 8 | v1 회귀 테스트(키 처리, 비용 방어) 통과 | **통과** | `python -m unittest discover -s tests` `70bc0a4`에서 401개, `7f9fafc`에서 520개, `c7b643e`(PR #11·#12 포함)에서 528개, `0a52b93`(P2 PR #13~#16 포함)에서 563개, **`d892b5c`(PR #17·#18 포함, T0 확정 기본값 `500`/`4096`과 테스트 추가·갱신 +1건)에서 564개** 통과(Gemini 키 없이, `TEST_REPORT.md`의 2026-12-03 항목). 키 마스킹(`test_client_api_key_never_reaches_server_logs`), 시간당 한도(`test_hourly_limit_is_shared_across_routes_and_scoped_to_session`), 동시 job 한도(`test_active_job_limit_returns_429`), 본문 413 포함. GitHub Actions `Tests`는 `main` `70bc0a4`에서 성공을 확인했고 이후 커밋에서는 이 문서에서 다시 확인하지 않았다 |

**T0 부분 실측 (2026-12-02, 호출 10회, 이력).** 이 10회 결과 파일은 저장소에 없다(`outputs/`는 git 제외). 아래 결정의 출발점이며, 2026-12-03의 T0 38회 실측(`docs/poc/gemini-schema.md`)이 이를 대체한다.
- 3회는 키 권한 문제(403)로 거절되어 모델에 닿지 않았다. 그 뒤 같은 키로 요청이 통했다.
- `gemini-3.5-flash-lite`는 `generateContent` + `response_schema`를 받는다(200).
- 그러나 **현재 `npcdoc/gemini_schema.py`의 스키마는 400을 냈다**("constraint가 너무 많아 서빙할 수 없다"). `maxItems`를 모두 빼면 200이고 서버 검증 `READY`였다. `maxItems`를 최상위 `nodes` 배열 하나에만 남겨도 400이었고, `enum`이나 `minItems`만 빼서는 해결되지 않았다. 각 변형은 1회씩만 했다.
- 따라서 1.3과 T1b가 전제한 "`maxItems`로 노드·옵션 수 제한"은 이 모델에서 그대로 쓸 수 없다. **결정(2026-12-03):** 스키마에서 `maxItems`를 모두 빼고, 개수 상한은 프롬프트, 생성 예산 소프트 검사, 문서 상한(`NpcDocument`) 세 겹으로 지킨다(1.3 5-1 "개수 상한 처리"). 이 결정은 변형별 1회 호출에 기댄 것이었으나, **T0 38회 재측정(2026-12-03)에서 `maxItems` 없는 스키마가 38/38 HTTP 200으로 수용되고 예산 초과가 0건이어서 확정했다.**
- `gemini-2.5-flash-lite`는 이 키로 404("신규 사용자에게 더 이상 제공되지 않음")였다. 비교 모델 호출은 쓸 수 없다.
- (당시) 안정성, 상한 준수, 토큰과 비용은 측정하지 못했다. 2026-12-03 T0 38회 실측이 이를 측정했다(`docs/poc/gemini-schema.md`).

**4절 밖이지만 공개(D1)에 필요한 항목 (5.1):** 저장소는 이미 공개 상태다(`gh repo view`: `PUBLIC`). 저장소 루트에 `LICENSE`(MIT, 패키지 안 `LICENSE.md`와 같은 전문)를 추가했고(`tests/test_repo_hygiene.py`가 두 파일이 같은지 확인한다), GitHub 저장소 설정에서 `secret_scanning`과 `secret_scanning_push_protection`이 `enabled`임을 확인했다(`gh api repos/:owner/:repo`). 아직 **끝나지 않은 것:** gitleaks 전체 재스캔, 실명 자료와 대회 자료 공개 여부의 사용자 확인, `runtime-v0.1.0` 태그 생성. 태그가 없어서 README와 export zip이 적은 태그 포함 주소로는 설치할 수 없다(`#main`으로 대신한다고 README에 적었다).

**T14 산출물:** `README.md`(v2 빠른 시작, Unity 런타임 설치, v1 deprecated 일정), `unity/com.npcsim.runtime/README.md`(설치 주소, 태그 없음 안내, zip 사용 순서), 샘플 `docs/samples/v1-bundle-sample.json`과 이를 실행하는 `tests/test_docs.py`. **v1 deprecated 날짜는 정해진 것이 없어서 쓰지 않았다**(조건으로만 적었다). 날짜는 사용자 결정이 필요하다.

### 2단계: "고치면서 쓰는 도구" (약 3~4주)

범위:
- 리비전 저장, diff, revert
- 편집 연산 API(`/edits`)와 대시보드 그래프 편집기(노드 텍스트, 옵션 연결, 조건 편집)
- 범위 지정 부분 재생성(`node_text`, `subtree`, `tone`, `ambient_lines`)과 diff 미리보기 승인
- 프로젝트 단위 World Spec 편집과 영향받는 NPC 일괄 재검증
- 착수 전 확인: Yarn 커스텀 커맨드 문서, ysc 라이선스·이미지 크기, 직접 넣은 `#line` 태그가 ysc를 통과하는지
- **Yarn Spinner export 어댑터**(Core v3.3.x / Unity v3.2.x)와 ysc CI 검증. FSM은 Yarn 변수로 표현한다(D2)
- 허브 순환 허용(2.4 순환 정책)
- `NpcSimIds.g.cs` 템플릿 생성
- 로컬라이즈 CSV export

완료 기준:
- [ ] 샘플 NPC 20개의 `.yarn` export가 ysc에서 오류 0건이고, Unity 2022.3 + Yarn Spinner 3.2 샘플 씬에서 대화를 끝까지 진행할 수 있다
- [ ] 같은 NPC를 다시 export해도 `#line` 태그가 바뀌지 않는다(번역 연결 유지)
- [ ] (2MB 이하 문서에서) 노드 텍스트 수정이 LLM 호출 없이 1초 안에 리비전을 만들고 재검증한다
- [ ] `subtree` 재생성이 잠긴 영역을 바꾼 비율이 0%다(서버 거부로 보장, 100회 테스트)
- [ ] World Spec에서 상태 이름을 바꾸면 프로젝트의 모든 NPC에 전파되고 검증이 통과한다
- [ ] 테스터 과제("기존 NPC에 퀘스트 분기 추가 후 Unity 반영")를 전체 재생성 없이 끝낸다

### 3단계: "팀과 운영" (이후)

범위:
- 멀티 인스턴스: Postgres, Cloud Tasks, 워크스페이스별 쿼터
- 워크스페이스, 멤버, API 키 발급·폐기, 대시보드 OAuth 로그인
- (수요가 확인되면) Ink, articy, Pixel Crushers 어댑터 조사와 구현
- (선택) Unity Editor 확장: 에디터 안에서 프로젝트 동기화(pull)와 검증 API 호출
- 관측성: job 지연, 실패율, LLM 토큰 사용량 대시보드

완료 기준:
- [ ] 인스턴스 2개 이상에서 job 생성과 조회가 일관되고, 인스턴스가 재시작돼도 job이 사라지지 않는다
- [ ] 인증 없는 요청은 전부 401을 받고, 키를 폐기하면 즉시 반영된다
- [ ] 사용자 Gemini 키가 DB, 큐, 로그 어디에도 평문으로 남지 않는다(감사 테스트)

---

## 5. 결정 사항

### 5.1 확정 (사용자 결정, 2026-11-29)

| ID | 결정 | 적용 시점 |
|---|---|---|
| D1 | 런타임 패키지를 **오픈소스로 공개**한다. 기본 배포는 git URL UPM(태그로 버전 고정)이고 zip 안 `.tgz`는 옵션이다. OpenUPM은 1.0 이후에 등록한다 | 1단계 |
| D2 | Yarn 경로의 NPC 상태는 **Yarn 변수**(`$npc_{name}_state`)로 시작한다. 대화 밖 상태 연동이 필요한 사례가 2건 이상 나오면 `com.npcsim.yarn` 브리지를 추가한다 | 2단계 |
| D3 | 사용자 키 job은 1~2단계에 요청을 받은 인스턴스 안에서 실행한다. 3단계에서 큐를 도입할 때 **KMS 봉투 암호화 + TTL 15분 이하**로 바꾼다 | 1~3단계 |
| D4 | 2단계까지 **BYOK 무료 + 제한된 데모 키**를 유지한다. 1단계에서 측정한 생성 비용으로 3단계 전에 크레딧 방식과 구독 방식 중 하나를 고른다 | 3단계 전 |

**D1의 영향: 저장소 전체 공개.** 런타임이 이 저장소 안(`unity/com.npcsim.runtime/`, 사용자 선택)에 있고 UPM git URL은 공개 저장소를 전제로 한다. 그래서 **서버 코드와 git 이력 전체가 함께 공개된다.** 공개 전에 할 일:
- [ ] **비밀값 점검:** 2026-11-29에 전체 이력을 빠르게 스캔했다. Google 키 패턴(`AIza…`)은 0건이었다. 할당 패턴 2건은 Secret Manager 참조 이름과 테스트 fixture 값이었다. `.env`, `*.pem`, `credentials`는 이력에 없었다. 공개 직전에 gitleaks 같은 도구로 한 번 더 전체 스캔한다. 노출이 있으면 키를 폐기한다(이력 재작성만으로는 부족).
- [x] **라이선스:** 저장소 루트에 **MIT** `LICENSE`를 추가했다(2026-12-03). 런타임 `package.json`의 `"license": "MIT"`와 패키지 안 `LICENSE.md`도 함께 둔다.
- [ ] **공개해도 되는지 확인:** `Build with Gemini XPRIZE.md`, `TEST_REPORT.md`, `blueprint.md`의 작성자 실명과 대회 자료를 공개해도 되는지 사용자가 확인한다.
- [x] GitHub secret scanning과 push protection을 켰다(2026-12-03, `secret_scanning`, `secret_scanning_push_protection` 모두 `enabled` 확인).

설계 결정:
- 원본은 v2 JSON이고, Yarn은 단방향 1순위 export다.
- **생성 시간 상한(사용자 결정):** 생성 전체 시간을 5분으로 제한한다. job은 300초, 동기 요청은 240초다. v2 생성과 재생성 job에도 같은 상한을 적용하고, LLM 재시도도 이 안에서 끝낸다. 상한을 넘기면 `FAILED`(사유 `timeout`)로 끝낸다.
- `nodes`와 `options`는 배열 형식으로 바꾸고 `response_schema`로 강제한다. `anyOf`와 깊은 중첩은 피한다.
- 컴파일 검증은 런타임 릴리스 CI에서 한 번 한다. 헤드리스 Roslyn은 보류한다.
- 지원 Unity 하한은 2022.3 LTS다.
- 1단계는 순환 금지(DAG), 2단계에 허브 순환을 허용한다.
- Yarn `#line` 태그는 `loc_key`에서 결정적으로 생성한다(ysc로 검증한 뒤 확정).

### 5.2 남은 확인 사항 (리서치·PoC)

| 항목 | 막는 작업 | 방법 |
|---|---|---|
| ~~기본 모델 `gemini-3.5-flash-lite`가 `maxItems` 없는 배열 스키마(중첩 4단계, enum, `nodes` minItems)를 반복 호출에서도 받는지. temperature 없이 출력이 안정적인지. 생성 예산을 얼마나 넘는지~~ **완료(2026-12-03)** | 1단계 T2 | T0 38회 실측(`docs/poc/gemini-schema.md`): 38/38 HTTP 200(400 0건), 기본 스키마 24/24 `READY`, 생성 예산 초과 0건, 샘플링 파라미터는 보내지 않음. 소프트 검사를 재시도로 바꾸지 않는 것으로 확정 |
| ~~최대 크기 World Spec의 enum이 400을 내는지, 낸다면 enum 값 총수 기준선~~ **완료(2026-12-03)** | 1단계 T2 | 최대 World Spec(enum 452개) 6/6 HTTP 200, 400 0건 → `V2_SCHEMA_ENUM_BASELINE = 500`으로 확정(`DEFAULT_ENUM_BASELINE`). 452를 넘는 스키마의 거부 지점은 재지 않았다 |
| ~~`max_output_tokens`를 이 모델이 따르는지, 적정 값~~ **완료(2026-12-03)** | 1단계 T2 | `over_max_output_tokens = 0`(상한 준수). 상한 없는 30회의 출력 최대 1,333 토큰, `4096` 2/2 `STOP`+`READY`, `512`에서 1건 `MAX_TOKENS` → `V2_GENERATE_MAX_OUTPUT_TOKENS = 4096`(최솟값 256)으로 확정(`DEFAULT_MAX_OUTPUT_TOKENS`) |
| scope별 모델 배정(상위 모델 사용 여부) | 2단계 `/regenerations` | **T13 실측 완료(2026-12-03, `docs/poc/bench-v1-v2.md`):** 1단계 v2 생성은 20컨셉 전건이 평균 `1.0회`(재시도 0/20)로 `READY` 20/20이어서 `gemini-3.5-flash-lite` 단일 모델로 충분하다(NPC당 추정 $0.001735, 중앙 지연 2.38초). **남은 것:** `subtree` 재생성·복잡 조건 분기의 상위 모델 도입 여부는 2단계 `/regenerations` 실측에서 품질·비용을 보고 평가한다 |
| Yarn 커스텀 커맨드 선언 방식 | 2단계 Yarn 어댑터 | Unity 문서 "Creating Commands and Functions" 확인 |
| ysc 최신 동작, 라이선스, 이미지 크기, 직접 넣은 `#line` 허용 여부 | 2단계 Yarn CI | ysc로 샘플 컴파일 |
| Unity CI 라이선스(game-ci는 Unity 라이선스 secret 필요) | 1단계 T11 | **사용자 조치 필요:** Unity Personal 라이선스 파일이나 계정을 GitHub secret으로 등록 |

---

## 6. 1단계 구현 작업 목록

전제:
- 기준 브랜치는 PR #1(`5b5b4fe`)이다.
- v1 API(`/api/v1/*`)와 v1 모듈은 1단계 동안 **그대로 두고**, v2는 새 모듈과 `/api/v2/*`로 나란히 추가한다. 기존 테스트 43개는 계속 통과해야 한다.
- 파일 경로는 제안이다. 구현 세션이 기존 구조에 맞게 조정할 수 있다.

| ID | 작업 | 파일 (신규 ★) | 선행 | 완료 기준 |
|---|---|---|---|---|
| **T0** | Gemini 배열 스키마 실측 PoC | ★`scripts/poc_gemini_schema.py`, ★`docs/poc/gemini-schema.md` | 없음(사용자 Gemini 키) | v2 스키마(중첩 4단계, World Spec enum)로 호출한다. **본 모델 `gemini-3.5-flash-lite` 32회 + 비교 모델 `gemini-2.5-flash-lite` 6회 = 38회, 상한 40회**(스크립트 구성, `80a79b1`). temperature는 보내지 않는다.<br>기록 항목: `response_schema` 수용 여부(400 INVALID_ARGUMENT 비율), 파싱 실패율, 서버 검증 통과율, 평균 입력·출력·**thinking** 토큰, 지연 시간, 호출당 비용 추정.<br>비교 모델이 접근 제한(사용 이력 없음)으로 실패하면 T0 실패로 치지 않고 사유만 기록한다. 본 모델이 스키마를 거부하면 단순화한 스키마 대안과 결과를 기록한다. 결과에는 scope별 모델 배정 제안을 포함한다.<br>**재측정 구성(2026-12-03 개정, T1b 개정 이후 실행):**<br>· 비교 모델은 이 키로 404였으므로 6회를 본 모델에 돌린다.<br>· 본 모델 38회(상한 40)를 이렇게 나눈다: ① `maxItems` 없는 기본 스키마 × 기본 World Spec 24회(안정성, 예산 초과율, 출력·thinking 토큰 분포) ② 같은 스키마 × **최대 크기 World Spec**(상태 50, 변수 200, 액션 100, 팩션 100) 6회(enum 크기로 400이 나는지) ③ ②가 400이면 enum 강등 단계별로 1회씩, 400이 아니면 `max_output_tokens` 설정 확인 8회.<br>· 추가 기록 항목: 생성 예산 초과 비율과 항목별 초과량, `max_output_tokens` 준수 여부.<br>· 결과로 정할 것: enum 값 총수 기준선, `max_output_tokens` 값, 예산 소프트 검사를 재시도로 바꿀지<br>**구현 상태(2026-12-03):** 스크립트 개정은 **PR #9**(`556282e`)로 머지되었다. 호출 상한 40회, 자동 재시도 없음, 첫 429에서 중단, API 키 마스킹, `--live` 없이는 아무것도 보내지 않는다(mock 테스트 `tests/test_v2_t0_script.py`)<br>**실측 완료(2026-12-03, `main` `0a52b93`, `--live --out outputs/t0`):** **38/38 호출, `stopped: "completed"`, 38건 모두 `gemini-3.5-flash-lite`.** 기본 24/24 `READY`(평균 입력 345, 평균 출력 683, 지연 중앙 2.0초), 최대 World Spec(enum 452) 6/6 HTTP 200·5/6 `READY`(`depth_exceeded` 1건), `max_output_tokens` 8회에서 상한 초과 0건(`512`에서 1건 `MAX_TOKENS`), 총 추정 비용 $0.079936. 결과는 `docs/poc/gemini-schema.md`에 기록했다. **확정:** `V2_SCHEMA_ENUM_BASELINE = 500`, `V2_GENERATE_MAX_OUTPUT_TOKENS = 4096`(최솟값 256), 생성 예산 소프트 검사 유지(재시도로 바꾸지 않음). 비교 모델 6회는 쓰지 않았다 |
| **T1** | v2 문서 모델 | ★`npcdoc/models.py` (WorldSpec, NpcDocument, Node, Option, Condition, Effect, `schema_version`) | 없음 | Pydantic 모델의 길이 제한은 기존 `schemas.py`의 `max_length` 값을 이어받는다. `id` 중복, 선언되지 않은 상태·변수·액션, 액션별 필수 필드 누락을 거부한다. 단위 테스트에 정상 3건, 오류 10건 이상 |
| **T1b** | Gemini `response_schema` 생성기 | ★`npcdoc/gemini_schema.py` | T1 | World Spec을 받아 enum이 채워진 스키마 dict를 만든다. 무시되는 키워드(`minLength` 등)와 `anyOf`가 없다는 것을 테스트로 확인한다. 중첩 깊이 4 이하.<br>**개정(2026-12-03, T0 부분 실측 반영):** 모든 배열에서 `maxItems`를 뺀다(최상위 `nodes`의 `minItems: 1`만 남김). 생성 예산 상수는 프롬프트와 생성 예산 검사가 함께 쓰도록 공개 상수로 둔다. enum 값 총수가 기준선을 넘으면 큰 enum부터 문자열로 바꾸는 강등을 넣는다. 테스트: 스키마 어디에도 `maxItems`가 없음, 강등 순서와 metrics 기록<br>**구현 상태(2026-12-03):** 위 개정을 **PR #6**(`9d179fc`)으로 구현·머지했다(`tests/test_v2_gemini_schema.py`). **기준선은 T0 38회 실측으로 확정했다: `DEFAULT_ENUM_BASELINE = 500`(환경 변수 `V2_SCHEMA_ENUM_BASELINE`).** 최대 World Spec(enum 452)이 강등 없이 6/6 통과했다. 이전 기본값 `100`은 T0 전의 자리표시였다 |
| **T2** | 생성 에이전트 v2 | ★`agents/generate.py` (기존 `design_agent.py`는 유지) | T0, T1b | `response_schema` + `previous_error` 재시도(최대 2회). 모델 이름은 설정값으로 둔다. 오류는 `orchestrator.public_error_message`를 재사용한다. Gemini를 mock한 테스트로 성공, 재시도, 429 경로를 확인한다. 생성 직후 `normalize_state_transitions`(1.3.2)를 적용하고 보정 건수를 metrics에 기록한다.<br>**추가(2026-12-03):** 프롬프트에 생성 예산 수치를 T1b와 같은 상수에서 넣는다. 생성 직후 **생성 예산 소프트 검사**를 한다(넘어도 문서 상한 안이면 받아들이고, info `generation_budget_exceeded`와 metrics `budget_overrun`을 남긴다. 재시도하지 않는다). `max_output_tokens`를 설정값으로 보낸다. 테스트: 예산 초과 문서가 재시도 없이 저장되고 info가 남음, 문서 상한 초과는 `previous_error` 재시도<br>**구현 상태(2026-12-03):** **PR #6**(`9d179fc`)으로 `generate_npc`를 구현·머지했다(검증의 critical 결과도 `previous_error`로 되돌려 최대 2회 재시도, 실패하면 `GenerationFailed`). **PR #10**(`0742a2d`)에서 호출별 입력·출력·thinking 토큰 수집(`gemini_client.collect_usage`)과 metrics 기록을 더했다. **T0 38회 실측으로 기본값을 확정했다: `DEFAULT_MAX_OUTPUT_TOKENS = 4096`(환경 변수 `V2_GENERATE_MAX_OUTPUT_TOKENS`, 최솟값 256).** 예산 소프트 검사는 초과 0건(37회)이어서 유지한다. 이 에이전트의 테스트는 Gemini mock이며(`tests/test_v2_generate.py`), 같은 모델의 실제 호출은 T0 스크립트(스키마 수용 PoC, 재시도 없음)와 **T13 20컨셉 `--live`**(`generate_npc` 전체 경로를 `run_generate_npc_pipeline`으로 라이브 실행: 20/20 `READY`, 호출 평균 1.0회, 재시도 0건, `budget_overrun` 0/20, `docs/poc/bench-v1-v2.md`)로 했다 |
| **T3** | 결정적 검증기 | ★`validation/graph.py`, ★`validation/rules.py`, ★`validation/simulate.py`, ★`validation/report.py` | T1 | 기준 `schemas.NpcBlueprint.validate_semantics`의 도달성·순환·깊이 규칙을 이식한다. 조건 변수와 타입, 효과, 막다른 노드(`is_end`), BFS 시뮬레이션(경로 수, 최장 깊이, 상태 전이 표)을 추가한다. 리포트는 v1 형식(`production_readiness`, `issues_by_severity`, `overall_score`)과 호환된다. v1 의미 검증 테스트를 v2 형식으로 모두 이식해 통과 |
| **T4** | ID·loc_key·C# 식별자 정규화 | ★`npcdoc/ids.py` | T1 | 노드·옵션 ID를 결정적으로 부여한다. `loc_key = npc.{npc_id}.{node_id}`. C# 식별자 변환(키워드, 숫자 시작, 한글, 중복)과 Yarn 노드·`#line` 문자 규칙을 지킨다. 같은 입력이면 같은 출력임을 테스트 |
| **T5** | v1 → v2 변환기 | ★`npcdoc/convert_v1.py` | T1, T3, T4 | v1 full bundle의 `required_conditions`를 v2 `conditions`로 최대한 변환하고, 못 바꾼 항목은 경고로 남긴다. v1의 암묵적 상태 전이는 `normalize_state_transitions`로 `set_state`를 붙여 보존한다(변환 후 `state_mismatch` 0건. 단, 효과가 20개로 꽉 찬 선택지는 예외로 major가 남는다). 테스트 fixture의 v1 번들이 모두 변환되고 v2 검증을 통과(또는 명시적 경고) |
| **T6** | v2 파이프라인 | ★`pipeline_v2.py` (기존 `orchestrator`의 job·owner·한도 로직 재사용) | T2, T3 | 생성 → 검증 → (실패 시 재시도) → 저장. developer_agent와 self-healing을 호출하지 않는다. metrics에 LLM 호출 수와 입력·출력 토큰을 기록한다. mock 기준 생성 1회당 LLM 호출 평균 2회 이하. 시간 상한(job 300초, 동기 240초)을 넘기면 `timeout`으로 끝나는 것을 테스트<br>**구현 상태(2026-12-03):** **PR #10**(`0742a2d`, 후속 수정 `c0b8185`)으로 `run_generate_npc_pipeline`과 비동기 `V2JobManager`를 구현·머지했다. v1과 생성 슬롯(`MAX_ACTIVE_JOBS`, `MAX_GENERATIONS_PER_HOUR`)을 공유하고, 작업 시간은 `GENERATION_JOB_DEADLINE_SECONDS`(초과 시 `timeout`)로 제한한다. 슬롯 누수 차단, 종료 경합 처리, 자동 `npc_id` 동시 충돌 재시도, 재시작 복구(`outputs/v2/.jobs/`, `interrupted`/`result_missing`)와 `client_api_key` 비저장을 mock 테스트로 확인했다(`tests/test_v2_pipeline.py`). 동기 240초 경로는 만들지 않았다(job만) |
| **T7** | v2 저장소 (owner 단위 파일) | ★`storage/documents.py` | T1 | 프로젝트, World Spec, NPC 리비전(부모 리비전 ID 포함)을 owner별 디렉터리에 원자적으로 쓴다. 다른 owner의 문서에 접근할 수 없음을 테스트 |
| **T8** | v2 API (최소) | `main.py` (라우터 추가), ★`api_v2.py` | T6, T7, T9 | 2.5절 중 `POST/GET projects`, `PUT world-spec`, `POST npcs`(job), `GET npcs/{id}`, `POST validate`, `POST exports` + 다운로드, `GET jobs/{id}`, `POST imports`를 구현한다. 세션 owner 격리, 413, 시간당 한도가 v2 라우트에도 적용됨을 테스트. v1 테스트 43개 회귀 없음<br>**구현 상태(2026-12-03):** 프로젝트·NPC·검증·가져오기·번들·Unity export 라우트는 PR #2에서 구현했고, **PR #10**(`0742a2d`)이 `POST /api/v2/projects/{pid}/npcs`(`202` + `Location: /api/v2/jobs/{job_id}`; 요청 `concept`, 선택 `npc_id`, `max_dialogue_depth`, `client_api_key`)와 `GET /api/v2/jobs/{job_id}`를 더했다. export는 계획의 `POST exports`가 아니라 동기 `GET .../exports/unity.zip`이다. 세션 격리(다른 세션의 job은 `404`), `413`, 한도 공유(`429` + `Retry-After`)는 mock 테스트로 확인했다(`tests/test_v2_api.py`) |
| **T9** | Unity zip export | ★`export/unity_zip.py`, ★`export/templates/README.md.tmpl`, ★`export/templates/NpcSimIds.g.cs.tmpl`(1단계에서는 비활성 옵션) | T1, T4 | 3.1의 구조를 따른다: manifest(파일 해시, `runtime_version` 범위), WorldSpec/NPC JSON, `strings.ko.csv`, validation 리포트. `.meta`는 넣지 않는다. 같은 입력이면 manifest의 시각 외에 바이트가 같음을 테스트. 다시 export해도 경로가 같음을 테스트 |
| **T10** | Unity 런타임 패키지 0.1 | ★`unity/com.npcsim.runtime/` (`package.json`, `Runtime/NpcController.cs`, `NpcDefinition.cs`, `WorldSpecAsset.cs`, `Conditions/`, `Actions/`, `Variables/`, `Editor/NpcJsonImporter.cs`, `Tests/Runtime/`, `Samples~/BasicDialogue/`) | T1 (JSON 계약만) | 3.3 API를 구현한다. ScriptedImporter가 `*.npc.json`과 `*.npcworld.json`을 임포트한다. PlayMode 테스트: 대화 진행, 조건 분기, `set_state`, 변수 효과, 지원하지 않는 `schema_version` 거부. 샘플 씬에 uGUI 대화창 |
| **T11** | Unity CI | ★`.github/workflows/unity-runtime.yml` (game-ci) | T10, **사용자 Unity 라이선스 secret** | Unity 2022.3 LTS와 Unity 6에서 컴파일 경고 0, PlayMode 테스트 통과. T9 export 샘플을 임포트하는 테스트 포함. 태그 `runtime-v*`를 push하면 `.tgz` 아티팩트를 만든다.<br>**공급망 고정(확정, `d22b694`):**<br>· 워크플로의 모든 액션은 커밋 SHA로 고정한다(`actions/checkout`, `actions/cache`, `actions/upload-artifact`, `actions/setup-node`, `game-ci/unity-test-runner`). game-ci `cliVersion`은 `v0.1.77`로 고정한다.<br>· **남은 위험:** game-ci가 내려받는 CLI 바이너리는 체크섬을 검증하지 않는다. Unity를 돌리는 `unityci/editor` 이미지도 내용(digest)이 아니라 태그로 고른다. 그래서 둘 다 내용으로 고정되어 있지 않다. 워크플로 주석에도 이 위험을 적어 둔다. 공개 전에 game-ci가 digest 고정을 지원하는지 다시 확인한다 |
| **T12** | 대시보드 v2 (최소) | `index.html` (v2 탭 추가) | T8, T9 | 아래 **T12 화면 목록과 완료 기준** 참고. NPC 생성 화면(T2/T6)은 T12b로 분리했고 PR #12(`c7b643e`)로 병합되었다(아래 **T12b**) |
| **T12b** | 대시보드 v2 NPC 생성 화면 | `index.html`, `tests/test_v2_dashboard.py` | T8(`POST npcs`·`GET jobs`), T12 | **구현·병합(2026-12-03, PR #12, `main` `c7b643e`).** v2 탭의 **NPC 생성**: 컨셉(1~4000자), `npc_id`(최대 64자), `max_dialogue_depth`(1~8)를 보내기 전에 브라우저에서 검사하고, 1회성 `client_api_key`(`type="password"`)는 제출 시 입력 칸에서 즉시 지워 서버·번들·메시지·화면에 남기지 않는다. `POST .../npcs`로 job을 시작한 뒤 `GET /api/v2/jobs/{job_id}`를 폴링하고, 생성 요청은 CPU 요청 대기열을 거치지 않으며(`mayCompute`), "화면 추적 중단"이나 v1 탭으로의 이동은 화면 추적만 멈춘다(서버 job은 계속될 수 있다). `POST` 응답을 기다리는 중 v1 탭으로 나가도 폴링이 시작되지 않는다. `COMPLETED`·`FAILED` 결과 카드와 서버의 9종 `error_code` 메시지를 보여 준다. v2 스크립트에 `innerHTML`·`eval` 류를 쓰지 않는다.<br>**P2 후속(2026-12-03, PR #16, `main` `0a52b93`):** 외부 CDN(Tailwind, 아이콘 스크립트)을 제거하고 로컬 `static/dashboard.css`와 로컬 SVG 아이콘으로 바꿨다. 서버 응답에 `Content-Security-Policy`와 보안 헤더(`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `frame-ancestors 'none'`)를 붙인다. `tests/test_v2_dashboard.py`에 7건을 더했다(외부 호스트 없음, 로컬 아이콘, 쓰는 유틸리티 클래스가 스타일시트에 정의됨, 테마, 캐스케이드 순서, 정적 자산과 nosniff, CSP).<br>**확인한 것:** mock 단위 테스트 15개(`tests/test_v2_dashboard.py`, PR #12의 8건 + PR #16의 7건), 모든 인라인 스크립트의 `node --check`, PR #12 시점의 모의 서버 브라우저 스모크. **확인하지 못한 것:** 실서버에서 실제 Gemini 키로 한 브라우저 생성 |
| **T13** | 측정: v1 vs v2 | ★`scripts/bench_v1_v2.py`, ★`tests/test_v2_bench_script.py`, ★`docs/poc/bench-v1-v2.md` | T6, T11 | 같은 컨셉 20개로 v1 C#의 Unity 컴파일 성공률(T11 CI 프로젝트에서 일괄 컴파일)과 v2의 검증 `READY` 비율·임포트 성공률을 잰다. 생성 1회의 LLM 호출 수, 토큰, 비용 추정을 기록한다(D4 입력)<br>**하네스 구현·병합(2026-12-03, PR #15, `33ab615`):** `scripts/bench_v1_v2.py`와 `tests/test_v2_bench_script.py`(21건, 모두 mock·오프라인). `--live` 없이는 계획만 출력하고 키를 읽지 않는다(dry-run은 exit 0, API 미호출). v1은 `Orchestrator.execute_pipeline`, v2는 `run_generate_npc_pipeline`과 Unity export zip을 임시 디렉터리에서 돌리고, 호출 수·토큰(입력·출력·thinking 분리)·지연·비용 추정을 기록한다. 429와 401/403에서 중단한다.<br>**서버 측 20컨셉 `--live` 실측 완료(2026-12-03, `main` `d892b5c`, `--live --mode both --limit 20`, `docs/poc/bench-v1-v2.md`):** 40/40 실행, `stopped: "completed"`, 총 추정 비용 $0.263606(v1 $0.228904 + v2 $0.034702), 모델 `gemini-3.5-flash-lite`. v2는 **20/20 `READY`**(`issue_count` 0, `budget_overrun` 0, Unity zip export 20/20), 평균 호출 **1.0회**(재시도 0/20), NPC당 $0.001735, 중앙 지연 2.38초. v1은 C# 20/20 생성(`NEEDS_UNITY_COMPILE` 20/20), 평균 호출 **3.85회**(self-healing 14/20, 총 15회 루프), NPC당 $0.011445, 중앙 지연 11.38초. 호출 -74.0%, 비용 -84.8%, 지연 -79.1%. 아티팩트(`v1_cs/*.cs` 20건, `v2_exports/*.zip` 20건)는 `outputs/`에 저장했고 git에는 없다.<br>**대기 중(미실측):** v1 C# 20건의 **Unity 컴파일 성공률**과 v2 zip 20건의 **Unity Editor 임포트 성공률**은 T11/Unity 일괄 컴파일·임포트(라이선스 secret 필요)가 있어야 재므로 지금은 "미실측"이다 |
| **T14** | 문서 | `README.md`, ★`unity/com.npcsim.runtime/README.md`, `docs/design-v2.md` | T8~T11 | 설치(git URL), 10분 퀵스타트, v1 deprecated 일정. 1단계 완료 기준(4절)을 체크한 결과를 기록 |

**T12 화면 목록과 동작 (1단계, 생성 제외)**
1. **프로젝트 목록과 생성:** 이름과 `project_id`(48자, 예약어와 형식 검사를 즉시 표시), World Spec JSON 편집(PUT world-spec, `If-Match` 충돌 시 다시 불러오기 안내)
2. **NPC 목록:** `npc_id`, 표시 이름, readiness 배지(READY / NEEDS_REVIEW / FAILED), `import_losses` 수, 최신 리비전 시각
3. **NPC 상세와 검증 리포트:** 심각도별 이슈와 위치, 경고와 info 구분, 시뮬레이션 요약(경로 수, 최장 깊이, `truncated` 표시), `import_losses` 목록(원래 조건과 사유), 문서 JSON 보기
4. **v1 가져오기:** v1 full bundle 업로드 → 변환 경고와 손실 표시 → 결과 NPC로 이동
5. **번들:** 다운로드, 그리고 새 프로젝트로 복원. 복원 후 "N개 NPC 확인 필요"를 표시하고 실패 NPC로 바로 가는 링크를 둔다
6. **Unity export:** `include_runtime`, `include_failed` 선택, 빠질 FAILED NPC 미리 보기, zip 다운로드
7. **삭제:** 프로젝트와 NPC 삭제 확인 대화상자("되돌릴 수 없음, 먼저 번들을 내려받으세요"와 번들 다운로드 버튼). 200 응답 본문의 삭제 개수를 표시
8. **공통:** 메모리 모드 배너(health `v2_storage: memory`), 409·413·422·429·503 오류를 사람이 읽을 수 있는 문장으로 표시(`Retry-After` 반영)
9. **요청 순서(구현 `87cf67e`, `index.html`):** 서버는 세션당 CPU 슬롯을 1개만 준다(2.5). 그래서 대시보드는 계산이 들어갈 수 있는 요청(쓰기, export, NPC 상세)을 **한 번에 하나씩 순서대로** 보낸다. 동시에 보내면 두 번째가 503을 받기 때문이다. NPC 목록은 계산하지 않으므로(캐시된 readiness만 줌) 이 순서를 기다리지 않는다.

**T12 완료 기준**
- [ ] 위 8개 화면(과 9의 요청 순서)이 v2 API만으로 동작한다. 서버 코드를 바꿀 필요가 없다(필요하면 별도 작업으로 보고)
- [ ] v1 화면과 v1 회귀 테스트가 그대로다
- [ ] 수동 시나리오가 memory와 file 두 모드에서 통과한다: v1 번들 가져오기 → 손실 확인 → 번들 다운로드 → 프로젝트 삭제 → 복원 → export zip 다운로드
- [ ] 이 시나리오의 체크리스트와 결과를 `TEST_REPORT.md`에 기록한다
- [ ] 키보드만으로 주요 흐름을 조작할 수 있고, 오류와 배너는 스크린 리더가 읽을 수 있다(`role="alert"`/`status`)
- [x] 사용자 Gemini 키 입력 UI는 T12 범위에 넣지 않았고 T12b에서 따로 추가했다(위 T12b 행)

**권장 순서와 병렬화**
- 트랙 A (Python 서버): T0 → T1 → T1b·T3·T4·T7 (병렬) → T2 → T5·T6 → T9 → T8 → T12
- 트랙 B (Unity): T10 → T11. T1의 JSON 계약이 정해지면 트랙 A와 따로 진행할 수 있다. **별도 구현 세션 1개로 분리하기를 권장한다.**
- 마무리: T13 → T14. 1단계 완료 기준(4절)을 판정한다.

**1단계 범위 밖** (2단계로): 리비전 diff와 revert UI, `/edits`와 `/regenerations`, Yarn export, 허브 순환, `NpcSimIds.g.cs` 활성화.

## 부록 A. v1 → v2 모듈 대응 (제거·유지 목록)

기준: PR #1 최신 커밋 `20d2502`(QA 스캐너 교체, Gemini 오류 매핑, 저장 꺼짐 안내).

| v1 | v2 처리 | 비고 |
|---|---|---|
| `design_agent.py` | **유지·개편:** `agents/generate.py`(v2 스키마 + `response_schema`), `agents/regenerate.py`(범위 재생성) | `previous_error` 재시도 루프는 그대로 유지 |
| `developer_agent.py` | **제거:** `export/templates/*.cs.tmpl`(결정적)로 대체 | |
| `qa_agent.py` C# 검사: 리터럴·보간 스캐너(`_literal_end`, `_string_end`, `_hole_end`, `_strip_literals`), 코드 펜스 선택, 필수 패턴·괄호 균형·placeholder 검사 | **제거** | 검사할 LLM C#이 없어진다. 관련 회귀 테스트도 함께 정리한다 |
| `qa_agent._validate_blueprint` (링크, `state_context`, root 검사) | **유지·이전:** `validation/graph.py`로 옮기고 v2 규칙(도달성, 조건 변수, 효과)으로 확장 | 기존 테스트 케이스를 v2 형식으로 이식 |
| `qa_agent` 리포트 형식(`production_readiness`, `issues_by_severity`, `overall_score`) | **유지** | 대시보드 호환. 점수 산식은 v2 검사 항목에 맞게 다시 정함 |
| `run_self_healing_agent` | **제거** | 데이터 재시도만 남음 |
| `bulk_generator.py` | **대체:** `regenerate(scope=ambient_lines)` + `response_schema` | |
| `orchestrator.public_error_message` (429 → 할당량 안내, 400/401/403 → 키 오류 안내, 그 밖은 일반 메시지) | **유지** | 모든 LLM job 공통 오류 매핑으로 사용 |
| 사용자 키 비저장 원칙, `MAX_ACTIVE_JOBS` 비용 방어 | **유지** | 3단계에 워크스페이스 쿼터로 확장 |
| 저장 꺼짐(`PERSIST_GENERATIONS=false`) 안내 UX, full bundle 다운로드·업로드 복원 | **1단계 유지, 2단계 재검토** | 2단계에 리비전을 서버에 저장하면 "저장 안 함" 모드의 의미를 다시 정해야 함(익명 체험 모드로 남길 수 있음) |
| `orchestrator.py` 인메모리 job | **대체:** `jobs/` (DB와 큐) | 아래 "메인 체크아웃 변경과 겹치는 부분" 참고 |
| `index.html` | **대체:** 대시보드 v2(프로젝트 목록, NPC 그래프 편집기, diff 보기, export) | |

**기준 코드에 머지된 보안·영속화 변경 (확정, `5b5b4fe`)**

메인 체크아웃 작업이 PR #1에 머지되었다. v2는 다음처럼 이어받는다.
- 파일 기반 job 상태 영속화를 1단계 "최소 영속화"로 그대로 쓴다. v2 문서 저장(T7)도 같은 원자적 쓰기 방식을 따른다. 3단계에서 Postgres와 Cloud Tasks로 바꾼다.
- 413 본문 한도(`RequestBodyLimitMiddleware`)를 v2 라우트 전체에 적용한다. `/imports`는 번들 크기를 고려해 별도 한도를 둘 수 있다.
- 세션당 시간당 한도(`MAX_GENERATIONS_PER_HOUR`)를 v2 생성과 재생성 job에 공통으로 적용한다. 3단계에서는 인증된 요청을 워크스페이스 키 쿼터로 넘기고, 세션 한도는 익명 체험 모드에 남긴다.
- 서명 세션 쿠키 `owner_id`가 1단계 소유자 단위다. `SESSION_SECRET`은 3단계 OAuth 세션 서명에도 재사용한다.
- 엄격한 blueprint 의미 검증(도달성, 순환, 깊이)은 T3에서 `validation/`으로 이식한다. v1 `schemas.py`는 v1 API가 남아 있는 동안 유지한다.

## 부록 B. 리서치 근거 (1·2차, 리서치 담당 세션 제공)

| 태그 | 내용 | 확인 수준 |
|---|---|---|
| R-1 | LLM이 생성한 Unity C#의 주 실패 원인은 API 환각과 통합 실패다. GROMIT(arXiv 2510.16952), arXiv 2603.07101, arXiv 2509.08847 | 논문 근거 있음. A와 B를 직접 비교한 벤치마크는 찾지 못함 |
| R-1 | Yarn Spinner: 무료·오픈소스, 평문 `.yarn`과 Yarn Project 구성, 3.x는 Unity 2022.3 이상, 스프레드시트 현지화 지원. 평문이라 LLM 출력을 검증하기 쉬움 | 확인됨 |
| R-1 | Ink, articy, Pixel Crushers 포맷 세부 | 미확인 |
| R-1 | Yarn: 옵션 조건 `-> 텍스트 <<if $x>>`, `<<once>>` 확인. `#line` 태그는 고유해야 하고 없으면 자동 부여(리서치 권고: 컴파일러에 맡김. 설계는 재export 안정성 때문에 결정적 태그를 직접 넣기로 함, 3.2). 최신 Core v3.3.x, Unity/Godot용 v3.2 | 확인됨 |
| R-1 | ysc CLI가 `.yarnc`와 Lines/Metadata CSV를 만듦(공식 README). 최신 동작, 라이선스, 이미지 크기, 커스텀 커맨드 선언 문서 | 일부 확인, 나머지 미확인 |
| R-3 | Docker + UnityEngine 스텁 + Roslyn 헤드리스 컴파일 | 1·2차 모두 근거를 찾지 못함(netstandard 참조 세트를 명시해야 할 가능성). **보류** |
| R-4 | (1차) 동적 키 맵(`additionalProperties`)은 거부된다는 보고 → (2차) 공식 문서는 `additionalProperties`를 지원 목록에 올림. 기본 모델(`gemini-3.5-flash-lite`)에서 실제로 어떻게 동작하는지는 실측 필요(T0) | 상충, 실측 필요 |
| R-4 | 공식 지원: enum, minItems/maxItems(강제), additionalProperties, anyOf, $ref/$defs, prefixItems, minimum/maximum. 무시: minLength/maxLength, min/maxProperties, uniqueItems, contains. 깊은 중첩은 400 INVALID_ARGUMENT(상한 미공개). anyOf는 복잡도가 곱해짐. propertyOrdering 키워드는 미확인(정의 순서는 유지된다고 함). **실측(T0 부분, 2026-12-03): `gemini-3.5-flash-lite`는 `maxItems`가 든 스키마를 400 "too many constraints"로 거부했다. 설계는 `maxItems`를 쓰지 않는다(1.3 5-1)** | 공식 페이지 요약본으로 확인(원문 전체는 미확인), maxItems는 실측과 상충 |
| R-4 | (옛 정보) 가격(1M 토큰당 입력/출력): 2.5 Flash $0.30 / $2.50, Flash-Lite 약 $0.10 / $0.40 | 제3자 집계. 아래 행으로 대체 |
| R-4 | 2026-12-01부터 `gemini-2.5-flash`는 `gemini-3.5-flash-lite`로 라우팅되고 그 요금($0.30 / $2.50 per 1M, 출력에 thinking 토큰 포함)이 적용된다. temperature, top_p, top_k는 무시된다. 2.5 계열은 사용 이력이 없는 계정에서 접근이 제한될 수 있다. 3.5에서 `generateContent` + `response_schema` 지원 여부는 미확인 | 공식 지원 중단 페이지(메인 세션 확인). 실제 호출로는 미검증(T0) |
| R-5 | 기존 도구(Dialog Generate AI, LoreCraft, NPCPilot, Inworld, Convai 등)는 텍스트 생성이나 런타임 대화 중 한쪽에 치우쳐 있다. 컨셉부터 검증, Yarn·데이터 export까지 한 흐름으로 묶은 도구는 검색에서 보이지 않았다 | 단정은 아님 |

**제품 포지셔닝 (R-5 반영):** v2의 차별점은 생성 품질 자체보다 **"생성 → 결정적 검증 → 부분 편집 → 엔진에 바로 반영"으로 이어지는 반복 워크플로**에 있다. 그래서 로드맵 우선순위는 이 흐름을 끝까지 잇는 기능(검증기, export, 편집 API)을 생성 품질 개선보다 앞에 둔다. 런타임 대화(Inworld, Convai 방식)는 범위 밖이다. 출시하는 게임에 LLM 호출이 들어가지 않는다는 점을 비용과 심사 측면의 장점으로 내세운다.

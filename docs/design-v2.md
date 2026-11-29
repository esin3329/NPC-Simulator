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
     ① 2.5-flash에서 실제로 동작하는지는 실측 전까지 모른다.
     ② `maxItems`/`minItems`는 강제되므로 노드·옵션 수 상한을 스키마로 걸 수 있다.
     ③ 순서가 보존되어 편집 연산과 diff가 `id` 기준으로 단순해진다.
     ④ 옵션과 노드가 같은 표현 방식(배열 + `id`)을 쓴다.
   - 스키마 작성 규칙(공식 지원 범위 기준):
     - 쓴다: `enum`(상태, 변수 키, 연산자, 액션 ID는 World Spec 값으로 enum을 만든다), `minItems`/`maxItems`, `minimum`/`maximum`
     - **무시되므로 서버에서 검증한다:** `minLength`/`maxLength`, `uniqueItems`(id 고유성), `min/maxProperties`, `contains`. 기준 코드 `schemas.py`의 Pydantic 길이 제한(`max_length`)을 그대로 이어받는다.
     - **피한다:** `anyOf`(분기 수만큼 복잡도가 곱해짐), 깊은 중첩(400 INVALID_ARGUMENT, 상한 미공개)
     - 중첩 깊이 목표: 루트에서 리프까지 **4단계 이하**(`root → nodes[] → options[] → conditions[]/effects[]`의 원소 객체). 실측(6절 T0)으로 확정한다.
   - 서버 검증기가 계속 맡는 것: 링크 무결성, 상태 일치, 도달성, 순환, 깊이. 스키마로는 표현할 수 없다.
6. **로컬라이즈 키를 둔다.** `text`와 함께 `loc_key`(예: `npc.guard_kim.n_root`)를 결정적으로 부여해 Unity Localization이나 CSV export에 연결한다.
7. **`runtime_simulation_sandbox`는 제거한다.** LLM이 지어낸 대화 로그 대신, 서버가 그래프를 직접 실행하는 결정적 시뮬레이션(2.4)으로 바꾼다.
8. **`schema_version`을 모든 문서에 둔다.** 런타임 임포터는 지원하지 않는 버전을 명시적으로 거부한다.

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

**모델 배정과 비용** `[R-4]` (가격은 1M 토큰당 입력/출력, 제3자 집계, 확인 필요)
- `full`, `subtree`: Gemini 2.5 Flash($0.30 / $2.50). 구조 생성 품질이 중요하다.
- `node_text`, `tone`, `ambient_lines`: Flash-Lite(약 $0.10 / $0.40)를 기본으로 하고, 품질이 떨어지면 Flash로 올린다. 모델은 설정값으로 바꿀 수 있게 한다.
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
PUT    /api/v2/projects/{project_id}/world-spec          (리비전 생성, 영향받는 NPC 재검증)

# NPC
POST   /api/v2/projects/{pid}/npcs                        {concept, options} → 202 {job_id}
GET    /api/v2/projects/{pid}/npcs
GET    /api/v2/npcs/{npc_id}                              (최신 리비전 + 검증 리포트)
GET    /api/v2/npcs/{npc_id}/revisions
GET    /api/v2/npcs/{npc_id}/revisions/{rev_id}
GET    /api/v2/npcs/{npc_id}/diff?from=r1&to=r3

# 편집
POST   /api/v2/npcs/{npc_id}/edits                        {base_revision, ops[]} → 200 {revision, validation}  (동기, LLM 없음)
POST   /api/v2/npcs/{npc_id}/regenerations                {base_revision, scope, target, instruction} → 202 {job_id}
POST   /api/v2/npcs/{npc_id}/revisions/{rev_id}:revert

# 검증
POST   /api/v2/validate                                   {world_spec, npc_document} → 리포트 (저장 없이 검사. CI나 에디터 플러그인용)

# Export
POST   /api/v2/projects/{pid}/exports                     {npc_ids|all, format: unity|yarn|ink|csv, runtime_version} → 202 {job_id}
GET    /api/v2/exports/{export_id}/download                (서명된 URL로 리다이렉트)

# Job
GET    /api/v2/jobs/{job_id}                              {status, stage, result_ref, error}

# 가져오기
POST   /api/v2/projects/{pid}/imports                     (v1 full bundle JSON → v2 문서 변환)
```

v1 엔드포인트(`/api/v1/*`)는 1단계 동안 유지하고 이후 deprecated로 표시한다.

---

## 3. Export 형식

### 3.1 Unity zip (기본)

```text
npcsim-export-{project_slug}-{yyyyMMdd-HHmm}.zip
├─ README.md                         설치 방법, 런타임 버전 요구사항, 씬 연결 3단계
├─ manifest.json                     schema_version, runtime_version 범위, 생성 시각, 파일 해시, 리비전 ID
├─ Packages/
│  └─ (선택) com.npcsim.runtime-{ver}.tgz   런타임을 같이 받는 옵션. 기본은 git URL이나 OpenUPM 안내
└─ Assets/NpcSim/{ProjectName}/
   ├─ WorldSpec.npcworld.json         ScriptedImporter가 WorldSpec ScriptableObject로 변환
   ├─ Npcs/
   │  ├─ guard_kim.npc.json           NpcDefinition ScriptableObject로 임포트
   │  └─ ...
   ├─ Localization/
   │  └─ strings.ko.csv               loc_key, ko(, en ...): Unity Localization에서 임포트 가능
   ├─ Generated/
   │  ├─ NpcSimIds.g.cs               (선택) 상수: 상태, 변수, NPC ID
   │  └─ Actions/                     (선택) 커스텀 액션 partial 스텁
   └─ Reports/
      └─ validation.json              export 시점 검증 리포트
```

- `.json`을 직접 넣는 방식(ScriptedImporter)을 기본으로 한다. `.asset`(YAML)을 서버에서 만드는 방식은 GUID 관리와 Unity 버전 직렬화 차이 때문에 피한다.
- 같은 프로젝트를 다시 export해도 파일 경로와 ID가 같다. 덮어쓰면 임포터가 기존 에셋을 갱신해 씬 참조가 깨지지 않는다.
- `.meta` 파일은 넣지 않는다. GUID는 Unity가 만들고, 덮어쓰기로 유지된다.

### 3.2 어댑터

| 우선순위 | 포맷 | 대상 | 변환 방식과 손실 |
|---|---|---|---|
| 1 | `yarn` (.yarn + Yarn Project) | Yarn Spinner 사용 팀 (무료·오픈소스, 3.x는 Unity 2022.3 이상) | 노드는 Yarn 노드(`title: npc_{id}`), 옵션은 `->`, 조건은 `<<if>>`나 옵션 뒤 조건, 효과는 `<<set>>`과 커스텀 커맨드. 상태 FSM은 변수 `$npc_{name}_state`로 표현. 프로필과 수치는 같은 zip의 JSON으로 제공. Yarn 현지화 기능(스프레드시트)과 `loc_key`를 연결 |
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
- 인증과 영속화는 최소한으로: 환경 변수에 둔 단일 워크스페이스 키, job과 문서는 SQLite나 Firestore에 저장(인스턴스 1개 전제)

완료 기준:
- [ ] Unity 2022.3 LTS와 Unity 6에서 런타임 패키지가 경고 없이 컴파일되고 PlayMode 테스트가 CI에서 통과한다
- [ ] `nodes` 배열 형식 + `response_schema`로 생성할 때 JSON 파싱과 형태 오류로 재시도하는 비율을 v1 대비 수치로 기록한다
- [ ] 샘플 컨셉 20개로 생성한 NPC 20개가 모두 서버 검증 `READY`이거나 사람이 읽을 수 있는 오류를 낸다(이상 종료 0건)
- [ ] 같은 컨셉 20개를 v1(LLM C#)으로 생성해 Unity에서 바로 컴파일된 비율을 측정하고, v2의 성공률과 함께 기록한다(직접 비교 근거 확보)
- [ ] 새 Unity 프로젝트에서 zip을 풀고, 패키지를 추가하고, NPC를 씬에 배치해 대화를 끝까지 진행하기까지 README만 보고 **10분 안에** 할 수 있다(사내 테스터 3명)
- [ ] 같은 NPC를 다시 export해서 덮어써도 씬에 있는 `NpcController.definition` 참조가 유지된다
- [ ] 생성 1회의 LLM 호출이 평균 2회 이하다(v1 대비 비용 감소를 수치로 기록)
- [ ] v1 회귀 테스트 중 남는 범위(키 처리, 비용 방어)가 통과한다

### 2단계: "고치면서 쓰는 도구" (약 3~4주)

범위:
- 리비전 저장, diff, revert
- 편집 연산 API(`/edits`)와 대시보드 그래프 편집기(노드 텍스트, 옵션 연결, 조건 편집)
- 범위 지정 부분 재생성(`node_text`, `subtree`, `tone`, `ambient_lines`)과 diff 미리보기 승인
- 프로젝트 단위 World Spec 편집과 영향받는 NPC 일괄 재검증
- **Yarn Spinner export 어댑터**와 Yarn 컴파일러 CI 검증 `[R-1]`
- `NpcSimIds.g.cs` 템플릿 생성
- 헤드리스 컴파일 PoC(dotnet SDK 이미지 + UnityEngine 스텁 + Roslyn) 평가 보고서 `[R-3]`
- 로컬라이즈 CSV export

완료 기준:
- [ ] 샘플 NPC 20개의 `.yarn` export가 Yarn 컴파일러에서 오류 0건이고, Unity 2022.3 + Yarn Spinner 3.x 샘플 씬에서 대화를 끝까지 진행할 수 있다
- [ ] 헤드리스 컴파일 PoC가 이미지 크기, 콜드 스타트, 1회 컴파일 시간을 측정하고 도입 여부 결정을 문서로 남긴다
- [ ] 노드 텍스트 수정이 LLM 호출 없이 1초 안에 리비전을 만들고 재검증한다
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

## 5. 열린 질문과 결정 필요 사항

결정됨:
- 원본은 v2 JSON, Yarn은 1순위 export 어댑터(2단계). 1.1 참고
- `nodes`와 `options`는 배열 형식으로 바꾸고 `response_schema`로 강제한다. 1.3 참고
- 컴파일 검증은 런타임 릴리스 CI에서 한 번 한다. 요청마다 하는 헤드리스 컴파일은 PoC 결과를 본 다음 결정한다. 1.4 참고
- 지원 Unity 하한은 **2022.3 LTS**로 한다(Yarn Spinner 3.x 요구사항과 맞춤).

열림 (사용자 결정 요청, 추천안 표시):

**D1. 런타임 패키지 배포 경로** (1단계 시작 전 결정)
| 선택지 | 장점 | 단점 |
|---|---|---|
| **(a) git URL UPM** (`https://github.com/.../npcsim-runtime.git#v0.1.0`) **← 추천 (기본)** | 인프라가 필요 없고, 태그로 버전을 고정할 수 있음 | 저장소가 공개돼야 함(비공개면 사용자에게 git 인증 필요) |
| (b) OpenUPM | 검색으로 찾을 수 있고, 패키지 매니저에서 업데이트 알림 | 공개 저장소와 등록 절차 필요. 1.0 전에는 이름을 선점하는 효과만 있음 |
| (c) zip에 `.tgz` 동봉 | 오프라인·비공개 환경에서도 동작 | 업데이트를 사용자가 직접 해야 함 |

추천: 1단계는 (a)를 기본으로 하고 (c)를 export 옵션으로 둔다. 1.0을 내면 (b)를 추가한다. 전제: 런타임 패키지를 공개(오픈소스)해도 되는지 사용자 확인이 필요하다.

**D2. Yarn 경로의 NPC 상태(FSM) 표현** (2단계 시작 전 결정)
| 선택지 | 장점 | 단점 |
|---|---|---|
| **(a) Yarn 변수만** (`$npc_{name}_state`, 전이는 `<<set>>`) **← 추천 (먼저)** | 추가 코드가 없고 Yarn 사용자에게 익숙함 | 대화 밖에서 상태에 반응하려면(애니메이션, AI) 사용자가 변수를 직접 구독해야 함 |
| (b) 얇은 브리지 패키지 `com.npcsim.yarn` (`<<set_state>>` 커맨드, `NpcController` 상태 이벤트 연동) | 두 경로가 같은 `StateChanged` 이벤트를 씀 | 관리할 패키지가 하나 늘어남. Yarn 버전을 따라가야 함 |

추천: (a)로 시작하고, 테스터 중 대화 밖 상태 연동이 필요한 사례가 2건 이상 나오면 (b)를 추가한다.

**D3. 사용자 Gemini 키를 작업 큐로 넘기는 방식** (3단계 큐 도입 전 결정)
| 선택지 | 장점 | 단점 |
|---|---|---|
| (a) 사용자 키 job은 큐를 거치지 않고, 요청을 받은 인스턴스 안에서 실행 (현재 방식과 같음) | 키가 메모리 밖으로 나가지 않음 | 인스턴스가 죽으면 job이 실패함(재시도 불가). 해당 인스턴스가 응답할 때까지 살아 있어야 함 |
| (b) KMS 봉투 암호화 + 짧은 TTL(15분 이하)로 job payload에 포함, 처리 후 즉시 폐기 | 멀티 인스턴스와 재시도가 가능 | KMS 의존성과 비용. 감사 테스트가 필요 |
| (c) job마다 Secret Manager 항목을 만들고 처리 후 삭제 | 접근 로그가 남음 | 호출이 많고 느림. 남은 항목을 정리해야 함 |

추천: 1~2단계는 (a)(인스턴스 1개 전제라 손해가 없음), 3단계 큐를 도입할 때 (b). (c)는 비용 대비 이득이 적다.

**D4. 요금제와 쿼터** (3단계 전 결정, 사업 판단)
| 선택지 | 내용 |
|---|---|
| **(a) BYOK 무료 + 제한된 데모 키 (현재) ← 추천 (2단계까지)** | 사용자 키로 무제한, 서버 데모 키는 세션·IP 단위로 제한 |
| (b) 프리미엄 크레딧 | 무료 크레딧을 준 다음 유료 충전. 1단계 토큰 비용 측정값으로 단가를 정함 |
| (c) 좌석 구독 | 팀 단위 월 구독. 편집기·버전 기능의 가치가 확인된 다음 검토 |

추천: 2단계까지 (a)를 유지하면서 1단계에서 생성 1회의 비용을 측정한다. 그 수치로 3단계 전에 (b)와 (c) 중 하나를 고른다. 이 항목은 기술 결정이 아니라 사용자(사업) 판단이다.

리서치에 추가로 요청할 항목:
- Yarn Spinner 3.x 문법 명세: 옵션 조건 문법, 커스텀 커맨드 선언 방식, 현지화 라인 태그(`#line:`) 생성 규칙. 서버에서 `YarnSpinner.Compiler`로 헤드리스 컴파일할 수 있는지와 라이선스
- Gemini `response_schema` 공식 지원 범위: 배열 `minItems`, `enum`, 중첩 깊이 제한, `additionalProperties`를 거부하는지 공식 확인
- 헤드리스 Roslyn PoC는 2단계 작업으로 넘겨도 된다(우선순위 낮음)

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

**메인 체크아웃 변경과 겹치는 부분 (보존 여부 미확정)**

메인 체크아웃에 커밋되지 않은 변경이 있다: job 영속화, 413 본문 크기 한도, 세션 쿠키 기반 rate limit, `SESSION_SECRET`. 보존이 확정되면 다음처럼 반영한다.
- job 영속화는 1단계의 "최소 영속화(인스턴스 1개)"를 그 구현으로 대체할 수 있다. 저장 형식이 v2 `jobs` 테이블 구조(1.5)와 맞는지만 확인한다.
- 본문 크기 한도(413)는 v2 API 전체에 그대로 적용한다. 특히 `/imports`와 `/validate`.
- 세션 쿠키 rate limit은 익명 체험 모드의 제한으로 유지하고, 3단계 워크스페이스 키 인증과 쿼터가 들어오면 인증된 요청은 키 단위 쿼터로 넘긴다. 두 방식은 공존한다.
- `SESSION_SECRET`은 3단계 OAuth 대시보드 세션 서명 키로 재사용한다.

## 부록 B. 리서치 근거 (1차, 리서치 담당 세션 제공)

| 태그 | 내용 | 확인 수준 |
|---|---|---|
| R-1 | LLM이 생성한 Unity C#의 주 실패 원인은 API 환각과 통합 실패다. GROMIT(arXiv 2510.16952), arXiv 2603.07101, arXiv 2509.08847 | 논문 근거 있음. A와 B를 직접 비교한 벤치마크는 찾지 못함 |
| R-1 | Yarn Spinner: 무료·오픈소스, 평문 `.yarn`과 Yarn Project 구성, 3.x는 Unity 2022.3 이상, 스프레드시트 현지화 지원. 평문이라 LLM 출력을 검증하기 쉬움 | 확인됨 |
| R-1 | Ink, articy, Pixel Crushers 포맷 세부 | 미확인 |
| R-3 | Docker + UnityEngine 스텁 + Roslyn 헤드리스 컴파일 | 근거와 비용 모두 미확인. PoC 필요 |
| R-4 | Gemini 구조화 출력은 동적 키 맵(`additionalProperties`)을 거부한다 | 보고는 있으나 공식 문서 확인 필요 |
| R-4 | 가격(1M 토큰당 입력/출력): 2.5 Flash $0.30 / $2.50, Flash-Lite 약 $0.10 / $0.40 | 제3자 집계 |
| R-5 | 기존 도구(Dialog Generate AI, LoreCraft, NPCPilot, Inworld, Convai 등)는 텍스트 생성이나 런타임 대화 중 한쪽에 치우쳐 있다. 컨셉부터 검증, Yarn·데이터 export까지 한 흐름으로 묶은 도구는 검색에서 보이지 않았다 | 단정은 아님 |

**제품 포지셔닝 (R-5 반영):** v2의 차별점은 생성 품질 자체보다 **"생성 → 결정적 검증 → 부분 편집 → 엔진에 바로 반영"으로 이어지는 반복 워크플로**에 있다. 그래서 로드맵 우선순위는 이 흐름을 끝까지 잇는 기능(검증기, export, 편집 API)을 생성 품질 개선보다 앞에 둔다. 런타임 대화(Inworld, Convai 방식)는 범위 밖이다. 출시하는 게임에 LLM 호출이 들어가지 않는다는 점을 비용과 심사 측면의 장점으로 내세운다.

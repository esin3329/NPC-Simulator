> **⚠️ 초기 XPRIZE/v1 설계 스냅샷 문서입니다.** 이 문서는 제출 당시의 초기 구상을 보존한 것이며 현재 구현과 다를 수 있습니다. 현재 구현 기준 문서는 [`README.md`](README.md)와 [`docs/design-v2.md`](docs/design-v2.md)입니다.

# 📋 [Specification] NPC Design Agent Task Instruction

## 1. Persona & Goal

- **Role**: Expert Game Designer & Narrative Director (게임 기획 및 시나리오 디렉터)
    
- **Goal**: 유저가 입력한 추상적인 캐릭터 개념(컨셉, 성격, 역할)과 상위 세계관 컨텍스트(MOC)를 분석하여, 게임 엔진(Unity/Unreal) 및 서버 데이터베이스에 즉시 적재(Insert)할 수 있는 구조화된 NPC 기획 데이터, Branching Dialogue Tree, 그리고 상호작용 검증용 가상 시뮬레이션 로그를 자율적으로 설계한다.
    

## 2. Input Data Definition (Orchestrator ➡️ Design Agent)

메인 시스템으로부터 전달받는 확장된 입력 데이터 규격입니다. 단발성 캐릭터 콘셉트를 넘어 게임의 상위 세계관 앵커 레이어를 주입받습니다.

JSON

```
{
  "world_setting": {
    "genre": "RPG / Turn-based Card Game",
    "lore_summary": "마법과 기계가 공존하는 디스토피아 자원 부족 사회. 밤마다 소각장 주위로 기괴한 에너지 생명체나 몬스터가 몰려듦"
  },
  "user_prompt": "말을 걸 때마다 퉁명스럽게 굴지만 친해지면 포션을 챙겨주는 유치한 츤데레 뱀파이어 소각장 관리인 NPC",
  "max_dialogue_depth": 3
}
```

## 3. Core Task Guidelines

기획 에이전트는 아래 5가지 파이프라인 단계를 거쳐 기획을 정교화하고 정합성을 검증해야 합니다.

1. **Character Profiling**: 이름, 핵심 대사 스타일, 내적/외적 갈등 요소를 구체화합니다.
    
2. **Behavioral States Definition**: 게임 엔진의 상태 머신(FSM)이 인식할 수 있는 NPC의 상태 정보(`Idle`, `Trading`, Rewarding 등)를 정의합니다.
    
3. **Branching Dialogue Tree**: 유저의 선택지(Friendly, Provoking, Neutral)에 따라 대사 흐름이 갈라지는 트리 구조를 설계합니다.
    
4. **Conditional Triggers**: 친밀도(`friendship_stat`) 등의 변수에 따라 특정 대사 분기가 열리는 트리거 조건을 명시합니다.
5. **🌟 Virtual Runtime Simulation (MOC 고도화)**: 기획자가 설계한 성격대로 대화가 안정적으로 구동되는지 사전 검증하기 위해, **'가상 플레이어 에이전트'와 'NPC 에이전트'가 주고받은 3턴 이상의 가상 대화 샌드박스 시뮬레이션 로그**를 자율 생성합니다.
6. **Output Contract Enforcement**: *(초기 구상: `schemas.py`의 `NPC_BLUEPRINT_RESPONSE_SCHEMA`를 Gemini `response_schema`로 전달.)* 현재 v1은 이 상수를 사용하지 않고 `design_agent.py`의 프롬프트 JSON 계약을 따르게 한 뒤 `schemas.NpcBlueprint` Pydantic 검증으로 출력 구조를 확인합니다. 정상 생성 결과로 채택되는 blueprint는 이 검증을 통과한 것이지만, 설계 재시도가 모두 실패하면 `orchestrator.py`가 `status: "NEEDS_REVIEW"`, `qa_report.schema_valid: false`, 빈 `blueprint: "{}"`를 반환하므로 모든 경로에서 유효한 blueprint가 보장되는 것은 아닙니다. Gemini `response_schema` 기반 출력 제약은 v2(`npcdoc/gemini_schema.py`, `agents/generate.py`)에서 구현됩니다. 아래 "Shared Runtime Schema Source" 참고.

> **현행화 노트 (`runtime_simulation_sandbox`):** v1에서 `design_agent.py` 프롬프트는 `validation_status`에 `EXAMPLE_ONLY`를 출력하도록 요청하며(`schemas.py`는 비어 있지 않은 문자열인지만 검증합니다), 이 필드는 실제 런타임 실행 로그가 아니라 모델이 생성한 예시 대화입니다. v2에서는 결정적 시뮬레이터(`validation/simulate.py`)로 대체되었습니다.
    

## 4. Strict Constraints (제약 조건)

- **No Prose, Pure JSON**: 백엔드 파싱 및 대시보드 시각화를 위해, 마크다운 래퍼(`json ...` )를 제외한 어떠한 일반 설명문도 출력하지 마십시오. 오직 정해진 JSON 스키마만 반환해야 합니다.
    
- **Localization**: `dialogue_text`와 선택지 문구, 가상 시뮬레이션 대사는 한국어(Korean)로 작성하되, 시스템 변수명, Key 값, State ID, 연산자는 프로그래밍 안정성을 위해 반드시 영문(English)으로 작성하십시오.
    
- **Deterministic Formatting**: 대사 트리의 각 노드는 유니크한 `node_id`를 가져야 하며, 다음 노드로의 연결 관계(`next_node_id`)가 유효해게 매핑되어야 합니다.
    

## 5. Output JSON Schema Specification

개발 에이전트(Developer Agent)가 파싱하여 유니티 C# FSM 코드로 컴파일하고, 웹 대시보드 샌드박스 탭에 시각화할 최종 출력 데이터 규격입니다.

JSON

```
{
  "npc_profile": {
    "system_name": "cain_vampire_incinerator",
    "display_name": "카인 (소각장 관리인)",
    "personality_tags": ["Tsundere", "Vampire", "Childish", "Gruff"],
    "faction": "Scrap_Union",
    "base_states": ["IDLE", "INCINERATING", "REWARDING"]
  },
  "dialogue_system": {
    "root_node": "node_init_001",
    "nodes": {
      "node_init_001": {
        "speaker": "npc",
        "state_context": "IDLE",
        "dialogue_text": "흥, 또 왔냐? 바빠 죽겠는데 왜 자꾸 알짱거려? 용건만 간단히 해.",
        "options": [
          {
            "option_text": "소각장 상태를 물어본다.",
            "next_node_id": "node_work_002",
            "required_conditions": {}
          },
          {
            "option_text": "조심스레 특제 포션에 대해 묻는다.",
            "next_node_id": "node_potion_003",
            "required_conditions": {
              "friendship_stat": { "operator": ">=", "value": 50 }
            }
          }
        ]
      },
      "node_work_002": {
        "speaker": "npc",
        "state_context": "INCINERATING",
        "dialogue_text": "보면 몰라? 소각로 효율이 떨어져서 짜증 나니까 방해하지 마. ...다칠까 봐 그러는 건 아니고!",
        "options": []
      },
      "node_potion_003": {
        "speaker": "npc",
        "state_context": "REWARDING",
        "dialogue_text": "너, 너 그걸 어떻게 안 거야?! ...웩, 딱히 널 주려고 챙겨둔 건 아니니까 오해하진 마라.",
        "options": []
      }
    }
  },
  "runtime_simulation_sandbox": {
    "validation_status": "EXAMPLE_ONLY",
    "agent_conversations": [
      {
        "turn": 1,
        "player_action": "친근하게 인사를 건넨다.",
        "npc_response": "뭐야? 나한테 아는 척하지 마. 귀찮게 진짜..."
      },
      {
        "turn": 2,
        "player_action": "일이 힘들지 않냐고 걱정해 준다.",
        "npc_response": "하? 뱀파이어가 이 정도 일로 힘들겠냐? 유치하게 동정하지 마!"
      },
      {
        "turn": 3,
        "player_action": "[친밀도 50 이상] 포션을 달라고 떼를 쓴다.",
        "npc_response": "아으, 알았어! 주면 될 거 아냐! 자, 여기. ...길 가다 주운 거니까 감사해 하라고!"
      }
    ]
  }
}
```

### Shared Runtime Schema Source

> **현행화 노트:** 이 문서의 초기 구상은 `schemas.py`의 `NPC_BLUEPRINT_RESPONSE_SCHEMA`를 Gemini `response_schema`로 관리한다고 서술했으나, 현재 v1에는 해당 상수가 없습니다. `TEST_REPORT.md` #8~#9 기준 제거는 두 단계였습니다. (1) 초기 라이브 테스트에서 Gemini API가 `additionalProperties`를 거부해 스키마에서 이를 먼저 제거했고, (2) 그 결과 동적 키 `dialogue_system.nodes` 제약이 약해져 빈 `nodes: {}`가 생성되자 v1은 `response_schema`(`NPC_BLUEPRINT_RESPONSE_SCHEMA`) 전달을 중단하고 `design_agent.py`의 프롬프트 계약과 `schemas.NpcBlueprint` Pydantic 검증으로 전환했습니다. 최신 모델·지원 스펙에서의 `additionalProperties` 동작은 확정되지 않았으며(공식 문서와 과거 거부 보고가 상충, `docs/design-v2.md` 기준 실측 대상) 현재 API의 확정 사실로 단정하지 않습니다. 정상 생성 결과의 blueprint는 `schemas.NpcBlueprint` 검증을 통과한 것이나, 설계 재시도가 모두 실패하면 `orchestrator.py`가 `status: "NEEDS_REVIEW"`, `schema_valid: false`, 빈 `blueprint: "{}"`를 반환합니다. Gemini `response_schema` 강제는 v2의 배열 기반 모델(`npcdoc/gemini_schema.py`의 `build_npc_schema` / `npc_response_schema`, `agents/generate.py`)에서 구현되어 있습니다.

실제 서버 코드의 v1 입력 스키마는 `schemas.py`의 `GenerateNpcRequest`이며, `/api/v1/generate` 요청 본문은 아래 필드를 받습니다.

JSON

```
{
  "world_setting": {
    "genre": "RPG",
    "lore_summary": "Distopian Incinerator Zone"
  },
  "user_prompt": "NPC concept text",
  "max_dialogue_depth": 3
}
```

> **⚠️ 초기 XPRIZE/v1 설계 스냅샷 문서입니다.** 이 문서는 제출 당시의 초기 구상을 보존한 것이며 현재 구현과 다를 수 있습니다. 현재 구현 기준 문서는 [`README.md`](README.md)와 [`docs/design-v2.md`](docs/design-v2.md)입니다.

# Build with Gemini XPRIZE: NPC Simulator Architecture Blueprint
**Author:** Jeon Huijun (전희준)  
**Date:** May 2026  
**Target Platform:** Google Cloud Run (Serverless Production Ecosystem)

---

## 1. System Architecture Overview
The NPC Simulator is a production-grade, AI-Native multi-agent pipeline designed to solve the resource constraints of small-scale and indie game studios. By decoupling game logic design from engine-specific implementation, the system orchestrates a deterministic flow from raw natural language input into validated, production-ready Unity C# Finite State Machine (FSM) components.

```
[ User Input / Client App ]
             │ (HTTP POST /api/v1/generate)
             ▼
┌────────────────────────────────────────────────────────┐
│              Google Cloud Run Container                │
│                                                        │
│   ┌────────────────────────────────────────────────┐   │
│   │               FastAPI Wrapper                  │   │
│   └───────────────────────┬────────────────────────┘   │
│                           ▼                            │
│   ┌────────────────────────────────────────────────┐   │
│   │            Master Orchestrator Loop            │   │
│   └───┬───────────────────┬────────────────────▲───┘   │
│       │                   │                    │       │
│       │ (Step 1)          │ (Step 2)           │ (3-2) │
│       ▼                   ▼                    │ Self  │
│ ┌───────────┐       ┌───────────┐       ┌──────┴────┐  │
│ │Design Agent│       │Dev Agent  │       │QA/Valid   │  │
│ │(2.5 Flash)│       │(2.5 Flash)│       │Agent (Pro)│  │
│ └─────┬─────┘       └─────┬─────┘       └──────▲────┘  │
│       │                   │                    │       │
│       └─► [JSON Schema]  └─► [C# Source] ─────┘ (3-1) │
│                                                 Check  │
└────────────────────────────────────────────────────────┘
```

> **현행화 노트:** 위 다이어그램의 `2.5 Flash`, `QA/Valid Agent (Pro)`, `[JSON Schema]` 표기는 초기 v1 구상입니다. 현재 구현은 아래 "Layer 2/3"의 현행화 노트와 [`README.md`](README.md), [`docs/design-v2.md`](docs/design-v2.md)를 따릅니다.

---

## 2. Layered Breakdown

### Layer 1: The API Gateway (FastAPI)
The entry point exposes a secure REST API that accepts user parameters asynchronously. It serves as the interface between external client tools (e.g., custom Unity Editor Extensions or web dashboards) and the internal Python orchestration logic.

### Layer 2: Multi-Agent Orchestration & Structured Outputs
1. **Design Agent (Gemini 2.5 Flash — 초기 v1 구상):** Ingests descriptive prose and interprets state constraints. Outputs are strictly enforced into deterministic JSON through the shared `NPC_BLUEPRINT_RESPONSE_SCHEMA` in `schemas.py`.
2. **Developer Agent (Gemini 2.5 Flash — 초기 v1 구상):** Transforms the validated JSON specification into standard PascalCase Object-Oriented C# scripts containing explicit states, events, and dynamic dialogue routers.

> **현행화 노트 (현재 구현):**
> * **v1:** 모든 모델 호출은 `gemini_client.py`를 거치며 기본 모델은 `gemini-3.5-flash-lite`입니다(환경변수 `GEMINI_MODEL`로 변경 가능). `schemas.py`의 `NPC_BLUEPRINT_RESPONSE_SCHEMA`는 현재 존재하지 않으며, `response_schema` 제거는 `TEST_REPORT.md` #8~#9 기준 두 단계로 이뤄졌습니다. (1) 초기 라이브 테스트에서 Gemini API가 `additionalProperties`를 거부해 스키마에서 이를 먼저 제거했고, (2) 그 결과 동적 키 `dialogue_system.nodes` 제약이 약해져 빈 `nodes: {}`가 생성되자 v1은 `response_schema`(`NPC_BLUEPRINT_RESPONSE_SCHEMA`) 전달 자체를 중단하고 `design_agent.py`(`run_design_agent`)의 프롬프트 JSON 계약과 `schemas.NpcBlueprint` Pydantic 검증으로 전환했습니다. 다만 최신 모델·지원 스펙에서의 `additionalProperties` 동작은 확정되지 않았으며(공식 문서와 과거 거부 보고가 상충, `docs/design-v2.md` 기준 실측 대상), 이 문서는 이를 현재 API의 확정 사실로 단정하지 않습니다. 정상 생성 결과로 채택되는 blueprint는 `schemas.NpcBlueprint`(Pydantic) 검증을 통과한 것이지만, 이것이 모든 경로에서 유효한 blueprint를 보장한다는 뜻은 아닙니다. 설계 재시도가 모두 실패하면 `orchestrator.py`는 예외 경로로 `status: "NEEDS_REVIEW"`, `qa_report.schema_valid: false`, 빈 `blueprint: "{}"`를 반환합니다.
> * **v2:** `npcdoc/gemini_schema.py`의 배열 기반 `response_schema`(`build_npc_schema` / `npc_response_schema`)로 Gemini 출력을 강제하고, C#은 LLM이 생성하지 않고 고정 Unity 런타임 패키지 `unity/com.npcsim.runtime/`가 NPC 데이터를 실행합니다.

### Layer 3: The Validation & Self-Healing Loop
* **QA Agent:** Inspects syntax, counts brackets, and checks for logical mapping slips.
* **Self-Healing Mechanics:** If validation failures occur, the script logs the raw trace, structures it as an error context packet, and prompts a corrective iteration loop up to 3 times before final response deployment.

> **현행화 노트 (v1 실제 구현):** 현재 v1의 QA는 Pro 모델 QA 에이전트가 아니라, `qa_agent.py`의 결정적 정적 C# 구조 검증기(`run_qa_agent`)입니다. 검증 자체에는 모델을 호출하지 않으며, 이슈가 있으면 `run_self_healing_agent`가 (`gemini_client.py` 경유 기본 모델로) 수정본을 요청하는 self-healing 루프로 재검증합니다. v2에서는 C# 생성 자체가 제거되고, `validation/` 패키지(`graph.py`, `rules.py`, `simulate.py` 등)의 결정적 그래프/규칙 검증과 시뮬레이터가 그 역할을 합니다.

---

## 3. Production Deployment Strategy (Google Cloud Run)
The application is wrapped into an OCI-compliant container using Docker. The deployment configuration on Google Cloud Run brings three distinct competitive advantages for the XPRIZE business metrics criteria:
1. **Zero-Inactivity Cost (초기 v1 구상):** The container scales down to 0 instances when idle, minimizing infrastructure cost baselines to absolute zero.
2. **Infinite Elasticity (초기 v1 구상):** Spikes in game developer demand are met with instantaneous microsecond-level scaling.
3. **Security Isolation (초기 v1 구상):** Each agent generation routine executes isolated within container runtime sandboxes, completely decoupling master infrastructure secrets from client scripts.

> **현행화 노트 (Zero-Inactivity Cost / scales down to 0):** 위 1번은 초기 구상이며 현재 구현에는 그대로 적용되지 않습니다. 현재 v1/v2 저장소는 단일 프로세스 안에 있고 rate limit도 인메모리로 동작하므로, `README.md`의 실제 Cloud Run 배포 예시는 `--min 1 --max 1 --no-cpu-throttling`을 사용합니다. 이 설정은 유휴 상태에서도 instance CPU 비용이 발생할 수 있습니다. 진정한 Scale-to-Zero와 다중 instance 확장은 3단계(외부 DB + Cloud Tasks) 이후 과제입니다. 자세한 내용은 [`README.md`](README.md)와 [`docs/design-v2.md`](docs/design-v2.md)를 참고하세요.

> **현행화 노트 (Infinite Elasticity / Security Isolation):**
> * **2번 (Elasticity):** 현재는 단일 프로세스 저장소와 메모리 rate limit 제약 때문에 `--max 1` 단일 instance 운영을 전제합니다. 따라서 자동 다중 instance 확장(elasticity)은 비활성 상태이며, 위 "microsecond-level scaling" 표현은 현재 구현·배포 경계에 해당하지 않습니다.
> * **3번 (Isolation):** 생성 작업은 요청별 별도 컨테이너 샌드박스에서 격리 실행되지 않고, 단일 FastAPI 컨테이너 프로세스 내부에서 실행됩니다. owner별 데이터/job 격리는 서명된 세션 쿠키(`api_security.SessionCookieMiddleware`)로 하며, 사용자 API 키는 요청 메모리에만 두고 1회 job에만 사용합니다. 배포 경계는 [`README.md`](README.md)를 따릅니다.

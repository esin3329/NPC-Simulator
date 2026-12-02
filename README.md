# NPC Simulator

Gemini 기반 멀티 에이전트가 게임 NPC 설계서, Unity C# FSM 컨트롤러, QA 리포트, 보너스 대사를 생성하고 저장하는 제품형 MVP입니다.

## 대상 고객

인디 게임 스튜디오, 소규모 콘텐츠 제작팀, Unity 프로토타이핑 팀처럼 반복적인 NPC 설계와 구현 검증에 많은 시간을 쓰는 소규모 게임 개발 조직을 대상으로 합니다.

## 핵심 문제와 해결

NPC 제작은 기획 문서, 대화 트리, 런타임 코드, QA 검증이 분리되어 있어 작은 변경도 반복 비용이 큽니다. NPC Simulator는 하나의 컨셉 입력에서 구조화된 JSON blueprint, Unity용 C# FSM 코드, QA 리포트, 저장 가능한 generation bundle을 한 번에 생성해 반복 제작 시간을 줄입니다.

## 주요 기능

- Gemini 기반 NPC design agent (기본 모델 Gemini 3.5 Flash-Lite, 환경 변수로 변경 가능)
- Gemini 호출 timeout과 일시 오류 자동 재시도
- Unity C# FSM controller를 생성하는 developer agent
- blueprint 상태·노드 연결·도달성·순환·요청 깊이를 검증하는 QA agent
- C# 정적 구조 검사와 self-healing loop를 통한 코드 재생성
- `generation_id` 기반 결과 저장 및 조회 API
- 모바일 companion UI를 고려한 컨셉 입력, 요약 확인, 출력 접힘 보기
- 대시보드에서 generation history 조회, blueprint, C# code, QA report, full bundle 다운로드
- job 기반 비동기 생성 API와 단계별 진행 상태 조회
- QA 요약, Unity C# 파일명/클래스명 메타데이터 제공
- 사용자 Gemini API 키를 저장하지 않고 1회 job에만 사용하는 비용 방어 모드
- Full bundle JSON 다운로드 및 업로드 복원 중심의 서버 저장 최소화 흐름
- Google Cloud Run 배포를 고려한 FastAPI 서버와 Dockerfile

## 대시보드 동작

- API 키 입력은 제출 시 브라우저 필드에서 지우며, 생성 bundle에는 저장하지 않습니다.
- 초기화는 브라우저의 요청과 화면 추적을 중단합니다. 서버가 이미 접수한 job은 계속 실행될 수 있고 화면에서 그 가능성을 알립니다.
- 복사와 다운로드는 유효한 결과가 있을 때만 활성화됩니다. 개별 다운로드는 선택한 JSON/C#/QA/대사와 일치하고, 전체 저장은 bundle을 내보냅니다.
- JSON bundle 업로드는 10 MiB 이하이며 필수 결과 구조를 검증합니다. 잘못된 파일은 현재 화면의 결과를 덮어쓰지 않습니다.

## 검증 범위

QA는 blueprint 구조와 대화 그래프를 검증하고, 생성된 C#의 필수 구조·기본 구문 오류를 정적으로 검사합니다. **Unity 컴파일이나 게임 런타임 동작은 확인하지 않으므로**, `PASSED`는 정적 검증 통과, `NEEDS_UNITY_COMPILE`은 Unity 프로젝트에서 별도 컴파일·동작 검증이 필요하다는 뜻입니다. 생성된 대화 시뮬레이션은 실행 로그가 아니라 모델이 작성한 예시입니다.

## 아키텍처

```text
Browser dashboard
  -> FastAPI /api/v1/generation-jobs
    -> Design Agent: Gemini blueprint JSON 생성
    -> Pydantic JSON/schema/graph validation
    -> Developer Agent: Unity C# FSM generation
    -> Static C# structure QA (not Unity compilation/runtime validation)
    -> Self-healing for static C# issues
    -> Bonus dialogue generation
    -> Generation bundle storage/download
```

## 로컬 실행법

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -c constraints.txt
export GEMINI_API_KEY="YOUR_API_KEY"
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

환경 변수 예시는 `.env.example`에 있습니다. 실제 비밀 값은 `.env`처럼 git에 포함되지 않는 파일이나 배포 환경 변수로 관리하세요. 앱은 시작 시 프로젝트 루트의 `.env`를 자동으로 읽되, 이미 설정된 환경 변수는 덮어쓰지 않습니다.

브라우저에서 `http://127.0.0.1:8000`을 열면 대시보드를 사용할 수 있습니다.

서버와 필수 설정 상태는 health endpoint로 확인할 수 있습니다.

```bash
curl http://127.0.0.1:8000/api/v1/health
```

`status`가 `degraded`이고 `gemini_api_key`가 `false`이면 서버 데모 키가 없다는 뜻입니다. 대시보드에서 사용자 Gemini API 키를 입력하거나 서버에 `GEMINI_API_KEY` 또는 `GOOGLE_API_KEY`를 설정해야 NPC 생성 API를 사용할 수 있습니다.

의존성 버전은 직접 의존성은 `requirements.txt`, 전이 의존성까지는 `constraints.txt`에 고정합니다. 갱신할 때는 `requirements.txt`의 버전을 바꾼 뒤, 새 Python 3.11 venv에서 `pip install -r requirements.txt`를 실행하고 `pip freeze` 결과로 `constraints.txt`를 교체하세요(파일 위 주석은 유지).

## 운영 환경 변수

```bash
GEMINI_API_KEY=optional_demo_key
GOOGLE_API_KEY=optional_demo_key
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_TIMEOUT_SECONDS=120 # 호출 1회당 timeout(초). 최소 10
GEMINI_MAX_RETRIES=2       # 첫 호출 뒤 추가 재시도 횟수. 0이면 재시도 안 함
SYNC_GENERATION_DEADLINE_SECONDS=240 # 동기 /generate 전체 시간 제한(초). 0이면 제한 없음
GENERATION_JOB_DEADLINE_SECONDS=300  # 비동기 job 하나의 전체 시간 제한(초). 0이면 제한 없음
MAX_ACTIVE_JOBS=2
MAX_GENERATIONS_PER_HOUR=10
MAX_REQUEST_BODY_BYTES=65536
MAX_HEALING_ATTEMPTS=3
BONUS_DIALOGUE_COUNT=10
PERSIST_GENERATIONS=true   # Cloud Run(K_SERVICE 설정 시) 기본값은 false
PERSIST_GENERATION_JOBS=true
JOB_RETENTION_SECONDS=3600
MAX_RETAINED_JOBS=100
# Set SESSION_SECRET to 64 random hex characters in production.
# Generate once: python -c "import secrets; print(secrets.token_hex(32))"
CORS_ORIGINS=*
```

기본 모델은 `gemini-3.5-flash-lite`입니다. Google의 [지원 중단 안내](https://ai.google.dev/gemini-api/docs/deprecations)에 따르면 2026-12-01부터 `gemini-2.5-flash` 요청은 이 모델로 연결됩니다. 기존 `.env`에 `GEMINI_MODEL=gemini-2.5-flash`가 남아 있다면 바꾸세요. 새 모델에서는 `temperature`가 무시되므로 에이전트는 이 값을 보내지 않습니다. 이 모델의 실제 API 호출과 생성 품질은 아직 검증하지 않았습니다.

`MAX_ACTIVE_JOBS`는 동기 API와 비동기 job을 합친 프로세스별 동시 생성 상한입니다. `MAX_GENERATIONS_PER_HOUR`는 서명된 브라우저 세션당 시간당 생성 상한이며, `MAX_REQUEST_BODY_BYTES`는 API 본문 크기 상한입니다. Cloud Run 인스턴스별 메모리 제한이므로 전체 서비스의 절대 비용 한도는 아닙니다. 쿠키를 지우면 새 세션이 발급되므로 인증 계정 기반 과금 제한으로 간주하면 안 됩니다.

브라우저는 서명된 `HttpOnly`, `SameSite=Lax` 세션 쿠키로 job과 저장 결과를 격리합니다. 이 쿠키는 로그인 계정이 아니라 같은 브라우저 세션을 구분하는 capability입니다. `SESSION_SECRET`을 32바이트 이상의 무작위 값으로 설정하면 세션 소유자 식별자가 안정적으로 검증됩니다. 비워 두면 프로세스마다 임의 키를 사용하므로 재시작이나 다른 인스턴스에서 기존 세션으로 접근할 수 없습니다. **고정된 secret은 identity만 보존하며 job/result 파일을 공유하거나 복구하지 않습니다.** 이전 세션 소유자 정보가 없는 저장 파일은 안전을 위해 API 목록/조회에서 숨깁니다.

`PERSIST_GENERATION_JOBS=true`는 `outputs/generations/.jobs/`에 제한된 job 상태만 원자적으로 기록합니다. 재시작 시 완료된 job은 결과 bundle이 저장되어 있을 때만 복구하고, 실행 중이던 job은 실패 상태로 바꿉니다. `JOB_RETENTION_SECONDS`(최소 60초)와 `MAX_RETAINED_JOBS`가 완료 job을 정리합니다. 클라이언트 API 키는 상태 파일에 기록하지 않으며 실패 메시지에서도 제거합니다. `PERSIST_GENERATION_JOBS` 기본값은 `PERSIST_GENERATIONS`를 따릅니다.

이 파일 저장은 단일 로컬 프로세스용 best effort입니다. Cloud Run 컨테이너 파일시스템은 durable/shared storage가 아니며 instance restart 후 보존을 보장하지 않습니다. 여러 instance의 job/result/rate-limit 상태도 공유되지 않습니다. durable background delivery와 복수 instance 운영에는 Cloud Tasks와 공유 durable storage가 필요합니다.

배포에서는 `PERSIST_GENERATIONS=false`, `PERSIST_GENERATION_JOBS=false`, 필요한 `SESSION_SECRET`, 명시적인 `CORS_ORIGINS`를 설정하세요. 사용자 API 키는 요청 본문으로만 전송되며 response, 로그, 저장 bundle에는 포함하지 않습니다. 세션 rate limit은 process-local best effort라서 강한 사용자별 quota 또는 결제 한도가 아닙니다.

`K_SERVICE` 환경 변수가 있으면(Cloud Run) `PERSIST_GENERATIONS` 기본값은 `false`입니다. 명시적으로 설정하면 그 값을 따릅니다. `PERSIST_GENERATION_JOBS` 기본값은 `PERSIST_GENERATIONS`를 따르므로 Cloud Run에서는 job 상태 영속화도 함께 꺼집니다(Cloud Run 파일시스템은 인스턴스별 메모리라 재시작 후 남지 않습니다).

사용자에게는 Gemini 할당량 초과(429)와 API 키/요청 거부(400/401/403)만 구체적인 고정 메시지로 보여 주고, 그 밖의 오류 상세는 서버 로그에만 남기며, 로그에 남길 때도 사용자 API 키는 `[REDACTED]`로 치환합니다.

본문이 `MAX_REQUEST_BODY_BYTES`를 넘으면 API가 `413`을 반환합니다. 동시 생성 또는 세션 시간당 제한은 `429`와 `Retry-After` 헤더로 반환됩니다.

Gemini API 버전은 `v1beta`를 사용합니다(`google-genai` 3.x의 SDK 기본값은 `v1`). 바꾸려면 SDK 환경 변수 `GOOGLE_GENAI_API_VERSION=v1`을 설정하세요.

네 에이전트(design, developer, self-healing, bonus dialogue)의 Gemini 호출은 모두 `gemini_client.py`를 거칩니다. 재시도는 HTTP 408, 429, 5xx와 timeout, 연결 끊김 같은 일시 오류에만 적용하며, 대기 시간은 약 1초, 2초, 4초로 늘어납니다(최대 30초). 429 응답이 대기 시간을 알려 주면 그보다 일찍 재시도하지 않으며, 그 시간이 30초를 넘거나 남은 전체 시간 안에 다시 호출할 수 없으면 재시도하지 않고 429를 반환합니다. 잘못된 API 키처럼 다시 보내도 결과가 같은 오류는 바로 실패합니다. timeout은 시도마다 적용되므로 호출 하나가 최대 `timeout x (1 + 재시도 횟수)`에 대기 시간을 더한 만큼 걸릴 수 있습니다. 응답의 `model_calls`는 재시도를 세지 않으며, 재시도한 요청은 API 사용량이 추가될 수 있습니다.

생성 한 번의 전체 시간에도 제한이 있습니다. 파이프라인은 Gemini를 여러 번 호출하므로 호출별 설정만으로는 전체 시간을 제한할 수 없습니다. 동기 `/api/v1/generate`는 `SYNC_GENERATION_DEADLINE_SECONDS`(기본 240초, Cloud Run 예시의 `--timeout 300`보다 짧게), 비동기 job은 `GENERATION_JOB_DEADLINE_SECONDS`(기본 300초, job 실행 시작부터)를 사용합니다. 0이면 해제하며 그 밖의 값은 최소 30초입니다. 남은 시간에 맞춰 각 시도의 timeout을 줄이고, 시간 안에 끝낼 수 없는 재시도는 건너뜁니다. 새 호출에 10초 미만이 남으면 동기 요청은 `504`를 반환하고, job은 `FAILED`와 `Generation exceeded the 5-minute limit. Please retry.` 같은 고정 메시지를 남깁니다(429처럼 이미 받은 HTTP 오류는 기존 메시지 그대로). 설계나 코드 생성 단계에서 넘기면 이렇게 실패합니다. 코드가 만들어진 뒤에는 결과를 버리지 않습니다. self-healing 도중에 시간 초과나 재시도를 다 쓴 일시 오류(429, 503 등)가 나면 마지막 코드와 QA 리포트를 `NEEDS_REVIEW`로 반환하고, `healing_interrupted`(`deadline` 또는 `error`)를 표시하며 보너스 대사는 건너뜁니다. 잘못된 API 키(403) 같은 영구 오류는 실패로 처리합니다. 보너스 대사는 남은 시간이 30초 미만이면 시작하지 않으며, 시간 초과나 재시도를 다 쓴 일시 오류가 나면 `bonus_assets`를 비우고 `bonus_assets_skipped`(`deadline` 또는 `error`)를 표시합니다. 이때 상태는 QA 결과를 따릅니다. 제한은 Gemini 호출에 적용되고 HTTP timeout은 연결·읽기 단계별이므로 근사치입니다.

## 테스트

외부 Gemini 호출 없이 핵심 검증 로직, 저장/조회 흐름, 설정 오류 응답을 확인하는 회귀 테스트를 실행할 수 있습니다.

```bash
python -m unittest discover -s tests -v
```

GitHub Actions(`.github/workflows/test.yml`)는 `main` push와 pull request마다 Python 3.11에서 같은 테스트를 실행합니다.

상세 테스트 결과, 발견된 문제, 적용한 개선, 남은 live Gemini 검증 절차는 `TEST_REPORT.md`에 정리되어 있습니다.

## API 예시

CLI 호출은 `npc-cookies.txt`에 서명 세션 쿠키를 보관하고 모든 API 요청에 재사용합니다. 이 파일은 capability token이므로 저장소에 커밋하지 마세요.

NPC 생성:

```bash
curl -c npc-cookies.txt -b npc-cookies.txt -X POST http://127.0.0.1:8000/api/v1/generate \
  -H "Content-Type: application/json" \
  -d '{
    "world_setting": {
      "genre": "RPG",
      "lore_summary": "Distopian Incinerator Zone"
    },
    "user_prompt": "폐쇄된 기록 보관소를 지키는 기억 수집가",
    "max_dialogue_depth": 3
  }'
```

응답에는 기존 `blueprint`, `code`, `qa_report`, `self_healing`, `bonus_assets`, `logs`와 함께 `generation_id`, `created_at`, `metrics`, `summary`, `unity_metadata`가 포함됩니다.

비동기 생성 job 시작:

```bash
curl -c npc-cookies.txt -b npc-cookies.txt -X POST http://127.0.0.1:8000/api/v1/generation-jobs \
  -H "Content-Type: application/json" \
  -d '{
    "world_setting": {
      "genre": "RPG",
      "lore_summary": "Distopian Incinerator Zone"
    },
    "user_prompt": "폐쇄된 기록 보관소를 지키는 기억 수집가",
    "max_dialogue_depth": 3,
    "client_api_key": "USER_GEMINI_API_KEY_OPTIONAL"
  }'
```

job 상태 조회:

```bash
curl -b npc-cookies.txt http://127.0.0.1:8000/api/v1/generation-jobs/{job_id}
```

저장된 결과 목록:

```bash
curl -b npc-cookies.txt http://127.0.0.1:8000/api/v1/generations
```

특정 결과 조회:

```bash
curl -b npc-cookies.txt http://127.0.0.1:8000/api/v1/generations/{generation_id}
```

## v2 API (개발 중)

`/api/v2`는 NPC를 데이터 문서로 다룹니다(`docs/design-v2.md`). v1 API와 v1 대시보드 화면은 그대로이고, 대시보드 위쪽의 **NPC 프로젝트 (v2)** 탭에서 프로젝트, 검증 결과, v1 가져오기, 번들, Unity export, 삭제를 다룰 수 있습니다. 지금 있는 것은 프로젝트, World Spec, NPC 조회·삭제, 검증, v1 번들 가져오기, 프로젝트 번들 다운로드·복원입니다. **생성과 job 조회는 아직 없습니다.** 모든 문서는 서명 세션 쿠키별로 분리됩니다.

| 라우트 | 설명 |
| --- | --- |
| `POST /api/v2/projects` | `{name, world_spec}`. `world_spec.project_id`를 지정하면 그대로 씁니다. 형식·길이(48자)·Windows 예약어 위반, 앞뒤 공백이나 줄바꿈, 내 다른 프로젝트와 대소문자만 다른 ID는 `422`, 이미 있으면 `409`입니다(대소문자 규칙은 번들 복원에도 적용). 생략하면 서버가 정합니다. 요청 본문은 64KB까지이며, 큰 World Spec은 생성 후 `PUT world-spec`(2MB)으로 넣습니다 |
| `GET /api/v2/projects`, `GET`·`DELETE /api/v2/projects/{pid}` | 목록, 조회, 삭제(**되돌릴 수 없음**) |
| `PUT /api/v2/projects/{pid}/world-spec` | `If-Match: "r1"` 필수. 저장 후 프로젝트의 모든 NPC를 다시 검증합니다. 리비전이 어긋나면 `412` |
| `GET /api/v2/projects/{pid}/npcs`, `GET`·`DELETE .../npcs/{npc_id}` | NPC 목록, 최신 리비전과 검증 리포트, 삭제(**모든 리비전, 되돌릴 수 없음**). 목록의 `readiness`는 저장된 리포트의 값이고, 아직 계산하지 않았으면 `null`입니다(목록 조회는 검증하지 않으며, NPC를 조회하면 계산됩니다). `latest_revision_at`, `import_loss_count`도 담깁니다 |
| `GET .../npcs/{npc_id}/revisions[/{rev}]` | 리비전 이력 |
| `POST /api/v2/validate` | `{world_spec, npc_document, max_depth?}`. 저장하지 않고 검사합니다 |
| `POST /api/v2/projects/{pid}/imports` | v1 번들을 기존 프로젝트에 가져오거나(`?npc_id=`로 이름 지정), v2 프로젝트 번들을 새 ID나 빈 프로젝트에 복원합니다. 기존 프로젝트에 복원하면 이름과 World Spec을 덮어쓰므로 `If-Match`가 필요합니다(`428`/`412`). 응답에 NPC별 readiness와 `failed_npcs`가 담깁니다 |
| `GET /api/v2/projects/{pid}/exports/unity.zip` | Unity 프로젝트 루트에 풀 zip. `include_runtime=true`면 런타임 tarball을 담고(서버에 패키지가 없으면 `501`), `include_failed=true`면 `FAILED` NPC도 담습니다. `npc_id`가 대소문자만 다르거나 Windows 예약어면 `409`이고, 예전에 저장한 `project_id`가 다른 프로젝트와 대소문자만 달라도 `409`입니다(번들을 내려받아 다른 ID로 복원한 뒤 원래 것을 삭제). zip에 담는 NPC끼리 `loc_key`가 겹치면 키는 바꾸지 않고, 겹치는 NPC를 export의 manifest·리포트·README에서 `NEEDS_REVIEW`로 표시합니다(대시보드의 NPC별 등급은 그대로) |
| `GET /api/v2/projects/{pid}/bundle` | World Spec과 NPC 최신 리비전, 가져오기 손실 기록을 담은 번들 |

v1 가져오기에서 버린 조건(`import_losses`)은 리비전과 번들에 함께 저장됩니다. 해당 선택지에 조건을 새로 넣거나 그 선택지를 지우기 전까지 검증 결과는 `READY`가 되지 않습니다.

저장 방식은 `PERSIST_GENERATIONS`를 따릅니다. 현재 방식은 `/api/v1/health`의 `v2_storage`(`file` 또는 `memory`)로 확인합니다.

| 한도 (환경 변수 `V2_*`로 변경) | file | memory |
| --- | --- | --- |
| 세션당 프로젝트 / 프로젝트당 NPC / NPC당 리비전 | 20 / 100 / 50 | 5 / 20 / 10 |
| 세션당 총량 / NPC 문서 1개 | 50MB / 2MB | 10MB / 2MB |

개수 한도를 넘으면 `409`, 크기 한도를 넘으면 `413`을 반환하며, 메시지에 무엇을 지울지 적습니다. 리비전이 넘치면 첫 리비전과 최신 리비전을 남기고 오래된 것부터 지웁니다. memory 모드는 24시간 동안 접근하지 않은 세션의 데이터를 지우고, 서버 전체 256MB를 넘으면 `503`을 반환합니다. 서버를 다시 시작하면 모두 사라지므로 번들을 내려받아 두세요. 본문 한도는 `/validate`와 `PUT world-spec`이 2MB, `/imports`가 해당 모드의 세션당 총량(file 50MB, memory 10MB, `V2_MAX_OWNER_BYTES`를 따름)이고 그 밖은 `MAX_REQUEST_BODY_BYTES`입니다. 세션당 총량을 넘으면 `413`과 `"reason": "owner_quota"`를 반환합니다. file 모드 서버의 큰 번들은 memory 모드 서버에 올릴 수 없습니다. `/imports` 본문은 끝날 때까지 메모리에 두므로 서버 전체에서 동시에 4개, 세션당 1개까지만 받고, 넘으면 본문을 받지 않고 `503`과 `Retry-After: 2`를 반환합니다(`V2_MAX_CONCURRENT_UPLOADS`). 본문 수신이 120초를 넘으면 `408`입니다(`V2_UPLOAD_TIMEOUT_SECONDS`).

CPU를 쓰는 라우트는 세션당 호출 한도가 있습니다: `/validate` 분당 30회, `/imports` 시간당 10회, `PUT world-spec` 분당 10회, Unity export 시간당 30회(`429`와 `Retry-After`). 이 작업은 서버 전체에서 동시에 2개까지만(`V2_MAX_CPU_TASKS`), 한 세션은 그중 1개까지만 실행하며, 넘으면 `503`과 `Retry-After: 2`를 반환합니다. 세션 쿠키는 새로 받을 수 있으므로 이 전역 상한이 실제 방어선입니다. export와 아래의 리포트 계산을 제외한 GET 조회에는 호출 한도가 없습니다. NPC 검증 리포트는 리비전을 쓸 때 계산해 저장해 두고 GET에서는 읽기만 합니다. World Spec이나 검증 규칙(`VALIDATOR_VERSION`)이 바뀌어 저장된 리포트가 없을 때만 GET이 계산하며, 이때는 CPU 동시 실행 상한과 세션당 분당 120회 한도(`V2_REPORT_COMPUTES_PER_MINUTE`)가 적용됩니다. 저장한 리포트는 세션당 총량에 포함되지만, 문서를 저장할 공간이 필요하면 리포트를 먼저 지웁니다. `If-Match`는 강한 비교를 하며(`W/` 태그는 불일치), `*`와 목록도 받습니다.

삭제하기 전에 번들을 내려받아 두세요. 삭제는 되돌릴 수 없습니다.

**두 저장 방식 모두 서버 프로세스 하나를 전제로 합니다.** Cloud Run에서는 `--max-instances=1`을 유지하고 uvicorn worker를 늘리지 마세요.

## Docker / Cloud Run 배포 개요

1. Google Cloud 프로젝트에서 Artifact Registry, Cloud Run, Secret Manager API를 활성화합니다.
2. Secret Manager에 32바이트 이상의 무작위 `SESSION_SECRET`을 저장하고 Cloud Run 서비스 계정에 secret 접근 권한을 부여합니다.
3. 공개 API 사용량 비용은 session cookie 제한으로 완전히 방어되지 않습니다. 초기 공개는 사용자 API 키 방식과 낮은 Cloud Run instance 상한으로 시작합니다.
4. Docker 이미지를 빌드하고 Artifact Registry에 푸시합니다.
5. Cloud Run 서비스로 배포하고 컨테이너 포트 `8080`을 노출합니다.
6. Docker 이미지의 health check는 `/api/v1/health`를 호출해 설정과 저장소 쓰기 상태를 확인합니다.
7. 서버 저장은 장기 보관이 아닙니다. 사용자가 Full bundle JSON을 다운로드하도록 안내합니다.

로컬 Docker 실행:

```bash
docker build -t npc-simulator .
docker run --rm -p 8080:8080 -e PORT=8080 -e PERSIST_GENERATIONS=false -e PERSIST_GENERATION_JOBS=false npc-simulator
```

Cloud Run 배포 예시:

```bash
gcloud run deploy npc-simulator \
  --image REGION-docker.pkg.dev/PROJECT/REPOSITORY/npc-simulator:latest \
  --region REGION \
  --allow-unauthenticated \
  --port 8080 \
  --memory 1Gi \
  --timeout 300 \
  --concurrency 6 \
  --min 1 \
  --max 1 \
  --no-cpu-throttling \
  --set-env-vars PERSIST_GENERATIONS=false,PERSIST_GENERATION_JOBS=false,MAX_ACTIVE_JOBS=6,MAX_HEALING_ATTEMPTS=3,BONUS_DIALOGUE_COUNT=10,CORS_ORIGINS=https://YOUR_APP_ORIGIN \
  --set-secrets SESSION_SECRET=npc-session-secret:latest
```

**메모리는 1GiB 이상으로 배포하세요.** v2 memory 모드는 저장하지 않는 작업을 서버 전체 256MB까지 메모리에 보관합니다(`V2_MEMORY_TOTAL_BYTES`). `--no-cpu-throttling`은 요청이 끝난 뒤에도 instance CPU를 할당하므로 in-process job이 실행될 수 있고, `--min 1`은 scale-to-zero 가능성을 낮추며 `--max 1`은 instance 확장을 한 개로 제한합니다. 이 설정은 idle CPU 비용을 발생시키며 Cloud Run은 instance를 재시작할 수 있으므로 job/result를 보장하지 않습니다. 비동기 API는 현재 best effort이며 durable background processing에는 Cloud Tasks와 공유 저장소가 필요합니다. `--timeout`은 HTTP 요청 제한이지 비동기 job의 보존/실행 보장이 아닙니다.

## Cloudflare 도입 단계

초기 공개는 Cloud Run의 `*.run.app` 또는 Cloud Run에 직접 연결한 동일 출처 도메인으로 충분합니다. 현재 dashboard는 same-origin API와 세션 쿠키를 전제로 합니다. `app.example.com`을 Cloudflare Pages로, `api.example.com`을 Cloud Run으로 분리하는 구성은 credentialed CORS, frontend `credentials: "include"`, 그리고 origin 간 쿠키 정책 설정이 필요하며 현재 지원하지 않습니다. 분리 전 해당 인증 경로를 구현하고 검증하세요.

## XPRIZE 카테고리 추천

추천 카테고리: **Small Business Services**

NPC Simulator는 소규모 게임 제작팀이 NPC 콘텐츠 제작과 검증을 빠르게 제품화하도록 돕는 업무 자동화 서비스에 가깝습니다.

## Gemini/Google Cloud 사용 지점

- Gemini 3.5 Flash-Lite(기본값): NPC blueprint 생성, Unity C# 코드 생성, self-healing, 보너스 대사 생성
- FastAPI on Google Cloud Run: 서버리스 API 및 대시보드 호스팅
- Google Secret Manager 권장: Gemini API 키 관리
- Artifact Registry 권장: Cloud Run 배포용 컨테이너 이미지 저장
